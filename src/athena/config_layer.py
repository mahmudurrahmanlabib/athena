"""The dashboard's layer over athena.yaml (Settings → Configuration, and the setup wizard's brain step).

Three files, beside the athena.yaml in use (or in data_dir when there is no athena.yaml or its folder is read-only, as
in Docker); athena.yaml itself is never written:
- athena.override.yaml: what the dashboard changed. config.load_config deep-merges it over athena.yaml (mappings
  merge, lists replace, connectors and mcp_servers merge by name, `{name: x, _remove: true}` drops one). Its
  `_dashboard: {enabled: false}` switch makes Athena ignore the whole file.
- .env: the dashboard's secrets as ATHENA_CFG_* variables, which the override names as ${VAR}. A secret is never
  written into YAML: any literal value of a secret-named field (tokens, keys, passwords, webhook secrets, private
  keys, cookies) moves to .env on save. The file stays mode 600 and every other line is kept.
- .athena-backups/: the previous override and .env, the last 10 of each.

Every write is validated as a whole (`Config.model_validate` of the merged result) before anything is written, and
written atomically. A few settings apply at once (LIVE); the rest wait for a restart (restart.py), and the chat app's
`athena acp` processes restart when `version()` changes (web/config_page.py sends it as X-Athena-Config).
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import tempfile
import types
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Union, get_args, get_origin

import yaml
from pydantic import BaseModel

from . import config_help
from .config import (
    _ENV_LINE,
    _ENV_PATTERN,
    ADDRESS_FIELDS,
    DASHBOARD_KEY,
    FEATURES,
    FILE_ENV,
    INBOUND_ONLY_SETTINGS,
    KEYED_LISTS,
    REMOVE_KEY,
    YAML_ONLY,
    Config,
    _interpolate,
    item_key,
    merge_config,
    override_enabled,
    override_location,
    read_env_file,
)
from .identity import GONE_WORDS
from .tool_levels import may_lower

if TYPE_CHECKING:
    from .runtime import Athena

MISSING: Any = object()
ENV_PREFIX = "ATHENA_CFG_"
BACKUPS = ".athena-backups"
KEEP_BACKUPS = 10
REF = _ENV_PATTERN  # exactly what Athena fills in: another reading of ${...} would miss a variable, or see one that isn't
# A field holding a secret, by its name (any depth: connector settings, MCP env and headers too).
SECRET_NAME = re.compile(r"(?i)(^|[_-])(token|secret|password|passwd|private_key|api_key|apikey|cookie|key|authorization)$")
# Every value under these is a secret, whatever its name (X-Workspace, GITHUB_PAT): MCP servers' and connectors' env
# vars and HTTP headers carry tokens, as connector_store already treats them.
SECRET_PARENTS = {"env", "headers"}
SECRET_PATHS = {"web.intake_token", "reviewers.*.token"}  # named explicitly, whatever the pattern says
# Fields naming the environment variable that holds a key: shown as "API key: set / not set" with Replace.
KEY_REFS = {"model.api_key_env", "models.*.api_key_env", "embeddings.api_key_env", "techwatch.nvd_api_key_env"}
PROVIDER_KEY_ENV = {"anthropic": "ANTHROPIC_API_KEY", "openrouter": "OPENROUTER_API_KEY", "openai": "OPENAI_API_KEY"}
REPLACE_LISTS = {"models": "id", "reviewers": "id"}  # edited item by item, written as a whole list
ITEM_FIELD = {**KEYED_LISTS, **REPLACE_LISTS}
# Applied to the running Athena when saved (the setup wizard already re-applies these); the rest need a restart.
LIVE = ("model", "models", "organization_name", "timezone", "policy")
LEVEL_BOUNDS = (0, 5)
BOUNDS: dict[str, tuple[float | None, float | None]] = {
    "policy.human_approval_from": LEVEL_BOUNDS, "policy.auto_allowed_up_to": LEVEL_BOUNDS,
    "reviewers.*.max_level": LEVEL_BOUNDS, "mcp_servers.*.level": LEVEL_BOUNDS, "acp_client_mcp_level": LEVEL_BOUNDS,
    "proactive.daily_briefing_hour": (0, 23), "web.port": (1, 65535), "proactive.max_concurrent_runs": (1, 50),
    "proactive.interval_seconds": (5, 86400), "team.nudges_per_hour": (0, 60),
}
LONG_TEXT = re.compile(r"template$")
SECRET_KEEP = "••••••••"  # stands for a stored secret in a YAML snippet: "keep it as it is"


class ConfigError(ValueError):
    def __init__(self, message: str, path: str | None = None):
        super().__init__(message)
        self.path = path


class NotAllowed(ConfigError):
    """A change this person's role may not make (lead_refusal, level_refusal): refused as a whole, whatever else in it is
    fine."""


# ----- paths: "policy.stall_hours", "connectors[chat].key", "reviewers[lead].token" ----------------------------------


@dataclass(frozen=True)
class Item:
    key: str


Seg = str | Item
_PATH_PART = re.compile(r"([^.\[\]]+)|\[([^\]]+)\]")


def parse_path(path: str) -> list[Seg]:
    segs: list[Seg] = []
    for name, key in _PATH_PART.findall(path):
        segs.append(Item(key) if key else name)
    if not segs:
        raise ConfigError(f"no such setting: {path!r}")
    return segs


def path_str(segs: list[Seg]) -> str:
    out = ""
    for seg in segs:
        out += f"[{seg.key}]" if isinstance(seg, Item) else (f".{seg}" if out else seg)
    return out


def pattern_of(segs: list[Seg]) -> str:
    """The help-text key of a path: list items become `*` (reviewers[lead].token → reviewers.*.token)."""
    return ".".join("*" if isinstance(s, Item) else s for s in segs)


def raw_get(tree: Any, segs: list[Seg]) -> Any:
    cur, top = tree, segs[0] if segs else None
    for seg in segs:
        if isinstance(seg, Item):
            if not isinstance(cur, list):
                return MISSING
            cur = next((x for x in cur if item_key(x, ITEM_FIELD.get(str(top), "name")) == seg.key), MISSING)
        elif isinstance(cur, dict) and seg in cur:
            cur = cur[seg]
        else:
            return MISSING
        if cur is MISSING:
            return MISSING
    return cur


def has_ref(value: Any) -> bool:
    return isinstance(value, str) and bool(REF.search(value))


def ref_name(value: Any) -> str | None:
    m = REF.search(value) if isinstance(value, str) else None
    return m.group(1) if m else None


# Settings that name a program Athena starts: an MCP server's (or a freescout_mcp connector's) command, args and env,
# and the claude/codex binary of the CLI providers. Only an Admin adds or changes them: a Lead never makes Athena run
# something an Admin didn't choose. A new setting that names a binary, script or path to execute belongs here. FreeScout's
# allow_http rides along: it lets the API key travel unencrypted (connector_store.FORBIDDEN_FROM_API).
# A model's endpoint rides along too: the model's API key is sent there, so moving it is moving the key. So does a
# field naming the variable a key is read from (KEY_REFS): naming ATHENA_SECRET_KEY there would send that instead.
MODEL_ENDPOINTS = ("model.base_url", "models.*.base_url", "embeddings.base_url")
RUNS_PROGRAMS = ("mcp_servers.*.command", "mcp_servers.*.args", "mcp_servers.*.env", "connectors.*.command",
                 "connectors.*.args", "connectors.*.env", "model.cli_path", "models.*.cli_path", "connectors.*.allow_http",
                 *MODEL_ENDPOINTS, *sorted(KEY_REFS))
PROGRAMS_WORDS = ("Only Admins add or change what Athena runs (MCP server commands, the CLI path), a model's endpoint "
                  "(its key is sent there), which variable a key is read from, or FreeScout's allow_http")


# Every ${VAR} in a value counts, not only its first: "${MINE}-${ATHENA_SECRET_KEY}" shows both.
REFS_WORDS = "Only Admins point a setting at an environment variable (${...}): it could show a server secret"


def _entry(segs: tuple[Seg, ...], i: int, v: Any) -> Seg:
    """How a path names an entry of the list at `segs`: by its name or id where people edit the list item by item, else
    by its place (as _externalize does)."""
    key = item_key(v, ITEM_FIELD[str(segs[0])]) if len(segs) == 1 and str(segs[0]) in ITEM_FIELD else None
    return Item(key) if key else str(i)


def ref_leaves(tree: Any, segs: tuple[Seg, ...] = ()) -> dict[tuple[Seg, ...], str]:
    """Every string in these settings that names an environment variable (${VAR}), by where it sits."""
    out: dict[tuple[Seg, ...], str] = {}
    if isinstance(tree, dict):
        for k, v in tree.items():
            out.update(ref_leaves(v, (*segs, str(k))))
    elif isinstance(tree, list):
        for i, v in enumerate(tree):
            out.update(ref_leaves(v, (*segs, _entry(segs, i, v))))
    elif has_ref(tree):
        out[segs] = tree
    return out


MOVES_REFS_WORDS = ("Only Admins change where an item that holds a secret (${...}) connects: the secret goes with it. "
                    "Paste a key of your own with the new address, or ask an Admin")
SAME_NAME_WORDS = "Two entries have the same name: only Admins save that, since one hides what the other holds"


def pasted_secret(segs: tuple[Seg, ...], value: str, given: set[str] | frozenset[str], tree: Any) -> bool:
    """A secret field holding nothing but the variable Athena itself keeps that field's secret in, filled in with this
    very change. Anything around it, or another ${VAR} beside it, isn't what someone pasted; and a field that holds no
    secret is shown to people, so no variable belongs there."""
    item = raw_get(tree, list(segs[:2])) if segs[0] == "connectors" else None
    var = env_var_for(list(segs))
    return (value == "${" + var + "}" and var in given
            and is_secret_path(list(segs), item.get("type") if isinstance(item, dict) else None))


def provider_key_var(provider: str) -> str:
    """The variable a key pasted for the team's model goes in, one per provider."""
    return f"{ENV_PREFIX}MODEL_{provider.upper().replace('-', '_')}_API_KEY"


def is_provider_key_var(var: str) -> bool:
    from .setup import PROVIDERS  # setup reads the database: not at import time

    return var in {provider_key_var(p) for p in PROVIDERS}


def is_setting(segs: list[Seg]) -> bool:
    """Whether there is such a setting. Athena ignores one there isn't, but a secret saved for it would still take a
    variable in .env, perhaps one that holds another setting's."""
    at: Any = Config
    for seg in segs:
        at, _ = _unwrap(at)
        if _is_model(at):
            if isinstance(seg, Item):
                return False
            known = at.model_fields.get(seg)
            if known is None:
                return at.model_config.get("extra") == "allow"  # a connector's settings are its own
            at = known.annotation
        elif get_origin(at) is list and (isinstance(seg, Item) or seg.isdigit()):
            at = get_args(at)[0]
        elif get_origin(at) is dict and not isinstance(seg, Item):
            at = get_args(at)[1]
        else:
            return at is Any or at is dict
    return True


def athena_named_key(path: str, value: Any, tree: Any) -> bool:
    """A key field pointing at the variable Athena itself names for it when someone pastes a key (set_key, the setup
    wizard): nobody chose another secret."""
    segs = parse_path(path)
    if pattern_of(segs) not in KEY_REFS or not isinstance(value, str):
        return False
    return value == env_var_for([*segs[:-1], str(segs[-1]).removesuffix("_env")]) or (
        path == "model.api_key_env" and value == provider_key_var(str(resolved(tree, "model.provider"))))


def _secret_leaves(node: Any, segs: list[Seg], kind: str | None) -> list[str]:
    """The secrets an MCP server or connector sends to its address: every ${VAR}, and every value under a secret's name,
    but not a connector's secrets that only check what comes in."""
    if segs[0] == "connectors" and len(segs) == 3 and segs[2] in INBOUND_ONLY_SETTINGS:
        return []
    if isinstance(node, dict):
        return [found for k, v in node.items() for found in _secret_leaves(v, [*segs, str(k)], kind)]
    if isinstance(node, list):
        return [found for i, v in enumerate(node) for found in _secret_leaves(v, [*segs, str(i)], kind)]
    if node in (None, "") or isinstance(node, bool):
        return []
    return [str(node)] if has_ref(node) or is_secret_path(segs, kind) else []


def held_secrets(tree: Any) -> dict[str, tuple[dict[str, str], list[str]]]:
    """Each MCP server and connector that holds a secret, by item (mcp_servers[web]): its address (as text: YAML reads
    some as dates or numbers), with a connector's type, which decides where some of them connect; and its secrets."""
    out: dict[str, tuple[dict[str, str], list[str]]] = {}
    for top in ("mcp_servers", "connectors"):
        items = tree.get(top) if isinstance(tree, dict) else None
        for x in items if isinstance(items, list) else []:
            key = item_key(x, "name")  # keyed as merge_config keys them: by name, else (a connector) by type
            if key is None or not isinstance(x, dict) or x.get(REMOVE_KEY):
                continue
            kind = x.get("type") if top == "connectors" else None
            leaves = _secret_leaves(x, [top, Item(key)], kind)
            if leaves:
                fields = (*ADDRESS_FIELDS, "type") if top == "connectors" else ADDRESS_FIELDS
                out[f"{top}[{key}]"] = ({f: str(x[f]) for f in fields if x.get(f)}, leaves)
    return out


def _digest(value: Any) -> str:
    return hashlib.sha256(str(value).encode()).hexdigest()


Pair = tuple[str, str]  # an address (as JSON) and the hash of a secret sent there


def secret_pairs(tree: Any) -> dict[str, set[Pair]]:
    """Which secret goes to which address, by item."""
    return {item: {(json.dumps(addr, sort_keys=True), _digest(v)) for v in leaves}
            for item, (addr, leaves) in held_secrets(tree).items()}


@dataclass
class TrustRecord:
    """What athena.override.yaml.trusted.json remembers between saves (hashes, no secrets): which secret an Admin sends
    to which address, and which secrets in the override a Lead pasted. Every other secret counts as an Admin's, so a
    record that is missing, restored from an older backup or written by an older Athena only makes Leads paste again."""

    pairs: dict[str, set[Pair]] = field(default_factory=dict)  # besides athena.yaml's own, which are read from it
    pasted: set[str] = field(default_factory=set)

    @classmethod
    def load(cls, text: str) -> TrustRecord | None:
        try:
            loaded = json.loads(text)
            if loaded["version"] != 2:
                return None
            return cls({str(k): {(str(a), str(d)) for a, d in v} for k, v in loaded["pairs"].items()},
                       {str(d) for d in loaded["pasted"]})
        except (ValueError, TypeError, KeyError, AttributeError):
            return None

    def dump(self) -> str:
        return json.dumps({"version": 2, "pairs": {k: sorted(v) for k, v in sorted(self.pairs.items())},
                           "pasted": sorted(self.pasted)})

    def after_save(self, before: Any, after: Any, base: Any, given: set[str], *, admin: bool) -> TrustRecord:
        """The record once `after` is saved. An Admin's save vouches only for what that save itself changed: a Lead may
        have staged the rest."""
        then, now, own = secret_pairs(before), secret_pairs(after), secret_pairs(base)
        typed = {item: {_digest(v) for v in leaves if _all_given(v, given)} for item, (_, leaves) in held_secrets(after).items()}
        pairs, pasted = {k: set(v) for k, v in self.pairs.items()}, set(self.pasted)
        if admin:
            for item in then.keys() | now.keys():
                was, new = then.get(item, set()), now.get(item, set())
                fresh = (new - was) | {p for p in new if p[1] in typed.get(item, set())}
                if fresh or was - new:
                    pairs[item] = (fresh | (pairs.get(item, set()) & new)) - own.get(item, set())
                    pasted -= {digest for _, digest in fresh}
        else:
            pasted |= {digest for digests in typed.values() for digest in digests}
        present = {digest for v in now.values() for _, digest in v}
        return TrustRecord({k: v for k, v in pairs.items() if v}, pasted & present)


def _all_given(value: Any, given: set[str] | frozenset[str]) -> bool:
    refs = _refs(value)
    return bool(refs) and given.issuperset(refs)


def moved_secrets(after: Any, before: Any, base: Any, trusted: TrustRecord | None,
                  given: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """MCP servers and connectors whose final settings send an Admin's secret to an address no Admin sent it to. Judged
    on the result, not the step, so stripping the secret, moving the item and putting the secret back is caught. A key
    just typed in (`given`) or pasted by a Lead before is not an Admin's; a pair that was there before this save sends
    nothing new; and athena.yaml's own pairs hold unless an Admin has since moved that item."""
    record = trusted or TrustRecord()
    then, own = secret_pairs(before), secret_pairs(base)
    in_base = {digest for pairs in own.values() for _, digest in pairs}
    known = in_base | {digest for pairs in then.values() for _, digest in pairs}
    out = []
    for item, (addr, leaves) in held_secrets(after).items():
        # An address that is itself a secret pasted with this change (a chat webhook's URL) is a new one.
        new_address = bool(given.intersection(_refs(addr)))
        where = json.dumps(addr, sort_keys=True)
        chosen = then.get(item, set()) | record.pairs.get(item, set())
        for value in leaves:
            digest = _digest(value)
            if _refs(value):
                if _all_given(value, given) or (digest in record.pasted and digest not in in_base):
                    continue
            elif digest not in known:
                continue
            pair = (where, digest)
            if not new_address and (pair in chosen or (pair in own.get(item, set()) and not any(d == digest for _, d in chosen))):
                continue
            out.append(item)
            break
    return out


def same_names(tree: Any, top: str) -> bool:
    """Whether two entries of this list go by the same name (or id)."""
    items = tree.get(top) if isinstance(tree, dict) else None
    keys = [k for x in (items if isinstance(items, list) else []) if (k := item_key(x, ITEM_FIELD[top])) is not None]
    return len(keys) != len(set(keys))


DB_WORDS = "Only Admins change database_url or data_dir: they hold every case, sign-in and secret"
ENABLED_WORDS = "Only Admins turn the dashboard's changes on or off"
PROVIDER_WORDS = "Only an Admin changes the model provider: its key and endpoint go with it"
WORKFLOW_WORDS = "Only Admins declare n8n workflows in the configuration: each sends its secret to its URL"
REVIEWERS_WORDS = "Only Admins change Reviewers: they are accounts, Admins’ among them"
SCOPE_WORDS = "Only Admins turn accounts or team scope on or off: who signs in, and who sees which product, rests on them"
PRIVATE_WORDS = "Only Admins let Athena fetch from private network addresses (diagnostics, the browser, watched pages, sources)"
BROWSER_WORDS = "Only Admins turn Athena's browser on or off"
WEB_WORDS = ("Only Admins change Athena's own address, its chat app's, or who it trusts there (web.*): sign-in links and "
             "sessions rest on them")
# Single settings only an Admin changes, and what a Lead is told. A new one that says where a key or a sign-in goes, or
# what an account rests on, belongs here.
HELD = {
    "database_url": DB_WORDS, "data_dir": DB_WORDS, "reviewers": REVIEWERS_WORDS,
    "features.accounts": SCOPE_WORDS, "features.team_scope": SCOPE_WORDS,
    "features.browser_tools": BROWSER_WORDS,
    **{f"web.{name}": WEB_WORDS for name in ("public_url", "host", "port", "chat_url", "cors_origins", "trusted_proxies")},
    "diagnostics_allow_private_targets": PRIVATE_WORDS,
    "automation.n8n.workflows": WORKFLOW_WORDS,  # each sends its secret to its URL, saved at start as the operator's own
    "model.provider": PROVIDER_WORDS, "model.base_url": PROGRAMS_WORDS, "model.api_key_env": PROGRAMS_WORDS,
    "model.cli_path": PROGRAMS_WORDS, "embeddings.base_url": PROGRAMS_WORDS, "embeddings.api_key_env": PROGRAMS_WORDS,
    "techwatch.nvd_api_key_env": PROGRAMS_WORDS,
    **{f"jev.{name}": PROGRAMS_WORDS for name in ("endpoint", "base_url", "api_key_env")},
}
ITEMS_HELD = tuple(p for p in RUNS_PROGRAMS if p.startswith(("mcp_servers.", "connectors.")))
CHOICE_FIELDS = ("provider", "base_url", "api_key_env", "cli_path")


def resolved(tree: Any, path: str) -> Any:
    """A setting as Athena reads it from these settings: left out, it has its default, which a written `null` has not
    (embeddings.api_key_env: null sends no key, leaving it out sends OPENAI_API_KEY). Every way to say "nothing" is None."""
    top, *rest = path.split(".")
    value = tree.get(top, MISSING) if isinstance(tree, dict) else MISSING
    if value is MISSING:
        value = Config.model_fields[top].get_default(call_default_factory=True)
    for name in rest:
        if isinstance(value, dict) and name in value:
            value = value[name]
        elif isinstance(value, BaseModel):
            value = getattr(value, name)
        else:  # left out of a block that is there
            value = _default(path) if isinstance(value, dict) else None
            break
    if path == "model.api_key_env" and not value:  # the provider's usual variable, which Athena reads then
        value = PROVIDER_KEY_ENV.get(str(resolved(tree, "model.provider")))
    return None if value is None or value in ("", [], {}) else value


def _default(path: str) -> Any:
    top, *rest = path.split(".")
    value = Config.model_fields[top].get_default(call_default_factory=True)
    for name in rest:
        value = value.get(name, False) if isinstance(value, dict) else getattr(value, name)  # a feature flag is off
    return value


def model_choices(tree: Any) -> dict[str, tuple[dict[str, Any], set[str]]]:
    """Every model people can pick, by id: its provider, endpoint, key variable and CLI path once filled in from `model`
    as Config.model_choices does, and which of them it takes from `model`."""
    base = {f: resolved(tree, f"model.{f}") for f in CHOICE_FIELDS}
    own = tree.get("model") if isinstance(tree, dict) else None
    out = {str((own or {}).get("id") or "default") if isinstance(own, dict) else "default": (base, set(CHOICE_FIELDS))}
    items = tree.get("models") if isinstance(tree, dict) else None
    for x in items if isinstance(items, list) else []:
        if not isinstance(x, dict) or x.get("id") is None:
            continue
        other = x.get("provider", base["provider"]) != base["provider"]
        inherited = {f for f in CHOICE_FIELDS if f not in x and not (other and f in ("base_url", "api_key_env"))}
        fields = {f: base[f] if f in inherited else (x.get(f) or None) for f in CHOICE_FIELDS}
        fields["api_key_env"] = fields["api_key_env"] or PROVIDER_KEY_ENV.get(str(fields["provider"]))
        out[str(x["id"])] = (fields, inherited)
    return out


def held(tree: Any) -> dict[str, Any]:
    """What only an Admin changes in these merged settings, by path, as Athena reads it: HELD, and what its MCP servers
    and connectors run. Model choices are judged apart (choice_refusal): much of one comes from `model`."""
    out = {path: resolved(tree, path) for path in HELD}
    for pattern in ITEMS_HELD:
        top, _, name = pattern.split(".")
        out.update({f"{top}[{item_key(x, 'name')}].{name}": x[name] for x in _items(tree, top) if x.get(name)})
    return out


def _items(tree: Any, top: str) -> list[dict[str, Any]]:
    """The MCP servers or connectors in these settings, without the ones an override only removes."""
    items = tree.get(top) if isinstance(tree, dict) else None
    return [x for x in (items if isinstance(items, list) else []) if isinstance(x, dict) and not x.get(REMOVE_KEY)]


def choice_refusal(before: Any, after: Any, own_key: Callable[[str, Any], bool]) -> str | None:
    """Why a non-Admin may not leave the model choices like this: one there before keeps its provider, endpoint, key and
    CLI path, and a new one uses all four as another choice has them. A provider no Admin chose would send customers'
    words to another company, or run a program (claude-code, codex) with the server's own login."""
    then, now = model_choices(before), model_choices(after)
    known = [fields for fields, _ in then.values()]
    for mid, (fields, inherited) in now.items():
        if mid in then:
            was, had = then[mid]
            for f in CHOICE_FIELDS:  # one that follows `model` before and after changes only as `model` may
                if fields[f] != was[f] and not (f in inherited and f in had) and not (
                        f == "api_key_env" and own_key(f"models[{mid}].{f}", fields[f])):
                    return PROVIDER_WORDS if f == "provider" else PROGRAMS_WORDS
            continue
        if fields not in known:
            return PROVIDER_WORDS if fields["provider"] not in [k["provider"] for k in known] else PROGRAMS_WORDS
    return None


def lead_refusal(before: dict[str, Any], after: dict[str, Any], base: dict[str, Any],
                 env: dict[str, str | None] | None = None, trusted: TrustRecord | None = None) -> str | None:
    """Why a non-Admin may not make this change to the merged settings (athena.yaml with the override), or None.
    Compared as a whole, before and after, so every way of getting there is caught: a reset, a raw save that leaves
    an Admin's line out, an item removed and added back. Whoever calls it merges as if the override were on, so a
    change staged while it is off is caught too."""
    given = {k for k, v in (env or {}).items() if v is not None}  # secrets typed in with this change
    if any(same_names(after, top) and after.get(top) != before.get(top) for top in ITEM_FIELD):
        return SAME_NAME_WORDS  # everything below tells entries apart by name

    def own_key(path: str, value: Any) -> bool:
        return isinstance(value, str) and value in given and athena_named_key(path, value, after)

    now, then = held(after), held(before)
    items = {f"{top}[{item_key(x, 'name')}]" for top in KEYED_LISTS for x in _items(after, top)}
    for path in sorted(now.keys() | then.keys(), key=lambda p: p != "model.provider"):  # the clearest reason first
        if path not in HELD and path.rpartition(".")[0] not in items:
            continue  # the whole server or connector is gone: that runs and sends nothing
        value = now.get(path)
        # A secret typed in now for a variable the setting already names changes it too, though it reads the same.
        if (value != then.get(path) or given.intersection(_refs(value))) and not own_key(path, value):
            return HELD.get(path, PROGRAMS_WORDS)
    if why := choice_refusal(before, after, own_key):
        return why
    known = (ref_leaves(before), ref_leaves(base))
    if any(not (any(k.get(p) == v for k in known) or pasted_secret(p, v, given, after)) for p, v in ref_leaves(after).items()):
        return REFS_WORDS
    if moved_secrets(after, before, base, trusted, given):
        return MOVES_REFS_WORDS
    return None


def is_secret_name(name: str) -> bool:
    return bool(SECRET_NAME.search(name)) and not name.endswith("_env")


def is_secret_path(segs: list[Seg], connector_type: str | None = None) -> bool:
    """A setting that holds a secret: by its name, under env or headers, or by its connector's type (a chat_webhook's
    url is its credential)."""
    if not segs:
        return False
    name = str(segs[-1])
    if pattern_of(segs) in SECRET_PATHS or is_secret_name(name):
        return True
    if len(segs) > 1 and not isinstance(segs[-2], Item) and segs[-2] in SECRET_PARENTS:
        return True
    if connector_type and len(segs) == 3 and segs[0] == "connectors":
        from .connector_store import is_secret  # connector_store imports accounts and the database: not at import time

        return is_secret(name, connector_type)
    return False


def env_var_for(segs: list[Seg]) -> str:
    """The .env variable the dashboard keeps a secret in: ATHENA_CFG_ and the setting's path. Paths into a list end in
    a hash of the exact path, because people name the items: `Vault` and `vault-` read the same once in capitals, and
    one would take the other's secret. Long enough that nobody finds a name with another one's hash."""
    parts = [s.key if isinstance(s, Item) else s for s in segs]
    name = ENV_PREFIX + re.sub(r"[^A-Z0-9]+", "_", "_".join(parts).upper()).strip("_")
    if not any(isinstance(s, Item) for s in segs):
        return name
    exact = json.dumps([[s.key] if isinstance(s, Item) else s for s in segs])
    return f"{name}_{hashlib.sha256(exact.encode()).hexdigest()[:16].upper()}"


def variable_users(*trees: Any) -> dict[str, set[tuple[Seg, ...]]]:
    """Which settings read each environment variable, as a ${VAR} or by its bare name in a field ending in _env."""
    out: dict[str, set[tuple[Seg, ...]]] = {}

    def names(node: Any, segs: tuple[Seg, ...]) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if isinstance(v, str) and v and str(k).endswith("_env") and not has_ref(v):
                    out.setdefault(v, set()).add((*segs, str(k)))
                names(v, (*segs, str(k)))
        elif isinstance(node, list):
            for i, v in enumerate(node):
                names(v, (*segs, _entry(segs, i, v)))

    for tree in trees:
        for segs, value in ref_leaves(tree).items():
            for var in _refs(value):
                out.setdefault(var, set()).add(segs)
        names(tree, ())
    return out


def quote_env(value: str) -> str:
    """A value as a .env line keeps it: bare when plain, else single quotes, else double quotes with escapes."""
    if re.fullmatch(r"[A-Za-z0-9_./:@+,=-]*", value):
        return value
    if "'" not in value and "\n" not in value and "\r" not in value:
        return f"'{value}'"
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "").replace("\n", "\\n") + '"'


def atomic_write(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# ----- the settings, generated from the pydantic models ---------------------------------------------------------------


@dataclass
class FieldSpec:
    path: str  # pattern, with * for list items: "models.*.label"
    name: str
    kind: str  # toggle number select text long lines checks model items connectors features yaml secret
    annotation: Any = None
    optional: bool = False
    options: list[tuple[str, str]] = field(default_factory=list)
    minimum: float | None = None
    maximum: float | None = None
    integer: bool = True
    children: list[FieldSpec] = field(default_factory=list)  # model: its fields; items: an item's fields
    key_ref: bool = False  # names the env variable that holds a key (shown with a key control)

    @property
    def label(self) -> str:
        return config_help.label_for(self.path, self.name)

    @property
    def help(self) -> str:
        return config_help.help_for(self.path)

    @property
    def live(self) -> bool:
        return self.path.split(".")[0] in LIVE


def _unwrap(annotation: Any) -> tuple[Any, bool]:
    origin = get_origin(annotation)
    if origin in (Union, types.UnionType):
        args = [a for a in get_args(annotation) if a is not type(None)]
        if len(args) == 1:
            return args[0], len(args) != len(get_args(annotation))
    return annotation, False


def _is_model(t: Any) -> bool:
    return isinstance(t, type) and issubclass(t, BaseModel)


def _choices(path: str, values: tuple[Any, ...]) -> list[tuple[str, str]]:
    if path.endswith("provider"):
        return [(str(v), config_help.PROVIDER_LABELS.get(str(v), str(v))) for v in values]
    named = config_help.CHOICE_LABELS.get(path, {})
    return [(str(v), named.get(str(v), str(v))) for v in values]


def spec_for(path: str, name: str, info: Any) -> FieldSpec:
    ann, optional = _unwrap(info.annotation)
    spec = FieldSpec(path=path, name=name, kind="yaml", annotation=ann, optional=optional)
    origin = get_origin(ann)
    if path in SECRET_PATHS or is_secret_name(name) and ann is str:
        spec.kind = "secret"
    elif path == "features":
        spec.kind = "features"
    elif path == "connectors":
        spec.kind = "connectors"
    elif ann is bool:
        spec.kind = "toggle"
    elif ann in (int, float):
        spec.kind, spec.integer = "number", ann is int
        for meta in getattr(info, "metadata", []) or []:
            for attr in ("ge", "gt"):
                if getattr(meta, attr, None) is not None:
                    spec.minimum = float(getattr(meta, attr))
            for attr in ("le", "lt"):
                if getattr(meta, attr, None) is not None:
                    spec.maximum = float(getattr(meta, attr))
        lo, hi = BOUNDS.get(path, (None, None))
        spec.minimum = spec.minimum if spec.minimum is not None else lo
        spec.maximum = spec.maximum if spec.maximum is not None else hi
        if path.endswith("weekday"):
            spec.kind, spec.options = "select", [(str(i), d) for i, d in enumerate(config_help.WEEKDAYS)]
    elif origin is Literal:
        spec.kind, spec.options = "select", _choices(path, get_args(ann))
    elif ann is str:
        spec.kind = "long" if LONG_TEXT.search(name) else "text"
        spec.key_ref = path in KEY_REFS
    elif _is_model(ann):
        spec.kind = "model"
        spec.children = [spec_for(f"{path}.{n}", n, f) for n, f in _ordered(ann.model_fields)]
    elif origin is list:
        (inner,) = get_args(ann) or (Any,)
        if inner is str:
            spec.kind = "lines"
        elif get_origin(inner) is Literal:
            spec.kind, spec.options = "checks", _choices(path, get_args(inner))
        elif _is_model(inner) and "." not in path:  # item-by-item editing is for top-level lists; deeper ones are YAML
            spec.kind = "items"
            spec.annotation = inner
            spec.children = [spec_for(f"{path}.*.{n}", n, f) for n, f in _ordered(inner.model_fields)]
    return spec


FIRST = ("provider", "name", "effort", "base_url", "api_key_env")  # a model's fields lead with these


def _ordered(fields: dict[str, Any]) -> list[tuple[str, Any]]:
    return sorted(fields.items(), key=lambda kv: FIRST.index(kv[0]) if kv[0] in FIRST else len(FIRST))


def sections() -> list[dict[str, Any]]:
    """Every Config field, in its section. A field no section names lands in Advanced, so none is ever missed."""
    named = {f for _, _, _, fields in config_help.SECTIONS for f in fields}
    out = []
    for key, title, line, fields in config_help.SECTIONS:
        names = list(fields) + ([f for f in Config.model_fields if f not in named and f not in YAML_ONLY] if key == "advanced" else [])
        out.append({"key": key, "title": title, "line": line,
                    "fields": [spec_for(n, n, Config.model_fields[n]) for n in names]})
    return out


def section(key: str) -> dict[str, Any]:
    found = next((s for s in sections() if s["key"] == key), None)
    if found is None:
        raise ConfigError(f"no such section: {key}")
    return found


# ----- reading form values --------------------------------------------------------------------------------------------


class Form:
    """A posted form: one value, or all values, of a name."""

    def __init__(self, items: list[tuple[str, str]]):
        self.items = items

    def get(self, name: str, default: str | None = None) -> str | None:
        return next((v for k, v in self.items if k == name), default)

    def getlist(self, name: str) -> list[str]:
        return [v for k, v in self.items if k == name]

    def has(self, name: str) -> bool:
        return any(k == name for k, _ in self.items)


def parse_value(spec: FieldSpec, form: Form, name: str, current: Any = MISSING) -> Any:
    """A field's posted value as JSON-like Python (what model_dump(mode='json') would give). Raises ConfigError."""
    raw = form.get(name)
    label = spec.label
    if spec.kind == "toggle":
        return form.get(name) in ("on", "true", "1")
    if spec.kind == "checks":
        allowed = {v for v, _ in spec.options}
        picked = [v for v in form.getlist(name) if v in allowed]
        if spec.optional and set(picked) >= allowed:  # every box: unset (an MCP server's `origins`: every run), as shown
            return None
        return picked
    if raw is None:
        return current
    if spec.kind == "number" or (spec.kind == "select" and spec.options and spec.path.endswith("weekday")):
        text = raw.strip().replace(",", "")
        if not text:
            if spec.optional:
                return None
            raise ConfigError(f"{label}: enter a number", spec.path)
        try:
            number: float = int(text) if spec.integer else float(text)
        except ValueError:
            raise ConfigError(f"{label}: {text!r} isn't {'a whole number' if spec.integer else 'a number'}", spec.path) from None
        if spec.minimum is not None and number < spec.minimum:
            raise ConfigError(f"{label}: at least {spec.minimum:g}", spec.path)
        if spec.maximum is not None and number > spec.maximum:
            raise ConfigError(f"{label}: at most {spec.maximum:g}", spec.path)
        return number
    if spec.kind == "select":
        if not raw and spec.optional:
            return None
        if raw not in {v for v, _ in spec.options}:
            raise ConfigError(f"{label}: choose one of {', '.join(v for v, _ in spec.options)}", spec.path)
        return raw
    if spec.kind in ("text", "long"):
        text = raw.replace("\r\n", "\n")
        text = text if spec.kind == "long" else text.strip()
        return None if (not text and spec.optional) else text
    if spec.kind == "lines":
        lines = [line.strip() for line in raw.replace("\r\n", "\n").split("\n") if line.strip()]
        return None if (not lines and spec.optional) else lines
    if spec.kind == "yaml":
        return parse_yaml(raw, label, spec.path, empty=None if spec.optional else _empty_of(spec.annotation),
                          current=current)
    raise ConfigError(f"{label} can't be changed here", spec.path)


def _empty_of(annotation: Any) -> Any:
    origin = get_origin(annotation) or annotation
    return {} if origin is dict else [] if origin is list else None


def parse_yaml(text: str, label: str, path: str | None = None, *, empty: Any = None, current: Any = MISSING) -> Any:
    if not text.strip():
        return empty
    try:
        value = yaml.safe_load(text)
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" (line {mark.line + 1})" if mark else ""
        raise ConfigError(f"{label}: that isn't valid YAML{where}", path) from None
    return restore_kept(value, current)


def mask_secrets(value: Any, every: bool = False) -> Any:
    """A value for a YAML snippet: literal secrets (by key name, or every value of an env or headers mapping) become
    SECRET_KEEP; ${VAR}s stay as they are."""
    if isinstance(value, dict):
        return {k: (SECRET_KEEP if (every or is_secret_name(str(k))) and isinstance(v, str) and v and not has_ref(v)
                    else mask_secrets(v, str(k) in SECRET_PARENTS)) for k, v in value.items()}
    if isinstance(value, list):
        return [mask_secrets(v) for v in value]
    return value


def restore_kept(value: Any, current: Any) -> Any:
    """SECRET_KEEP in a posted snippet means "the stored secret": put the current value back."""
    if value == SECRET_KEEP:
        return current if current is not MISSING else ""
    if isinstance(value, dict):
        cur = current if isinstance(current, dict) else {}
        return {k: restore_kept(v, cur.get(k, MISSING)) for k, v in value.items()}
    if isinstance(value, list):
        cur = current if isinstance(current, list) else []
        return [restore_kept(v, cur[i] if i < len(cur) else MISSING) for i, v in enumerate(value)]
    return value


def snippet(value: Any, every: bool = False) -> str:
    """`every`: the value is an env or headers mapping, all of whose values are secrets."""
    if value in (None, [], {}):
        return ""
    return yaml.safe_dump(mask_secrets(value, every), sort_keys=False, allow_unicode=True, default_flow_style=False, width=100)


# ----- the layer -------------------------------------------------------------------------------------------------------


@dataclass
class Saved:
    paths: list[str]
    live: list[str]  # top-level settings applied to the running Athena
    restart: list[str]  # top-level settings that wait for a restart
    moved_secrets: int = 0


class ConfigLayer:
    def __init__(self, config: Config):
        self.config = config
        self.config_file = Path(config.source_path) if config.source_path else None
        # athena.yaml as written; for a config made in code (tests), its explicit settings stand in for it.
        self._base_fallback = config._base_raw if config._base_raw is not None else config.model_dump(
            mode="json", exclude_unset=True)
        self.override_file = Path(config.override_path) if config.override_path else override_location(
            self.config_file, self._base_fallback)
        self.env_file = self.override_file.parent / ".env"
        # Which secret an Admin sends where, and which ones a Lead pasted (TrustRecord): a Lead moves only their own.
        self.trusted_file = self.override_file.with_name(self.override_file.name + ".trusted.json")
        self.boot = copy.deepcopy(config._boot_dump) if config._boot_dump is not None else config.model_dump(mode="json")
        self.error: str | None = config._override_error
        self._yaml_error: str | None = None
        self._version: tuple[tuple[Any, ...], str] | None = None
        # The role a person acts with right now (identity.actor_role), None for an account that is gone; set by Athena,
        # which knows people. A layer used on its own (no Athena) has only its caller to answer to.
        self.role_of: Callable[[str], str | None] = lambda by: "admin"
        # The model an older install's setup wizard keeps in the database, as `model:` would say it. It runs while neither
        # athena.yaml nor the override sets a model, so it is what a change is compared with then. Set by Athena too.
        self.wizard_model: Callable[[], dict[str, Any] | None] = lambda: None
        # Why someone who is neither an Admin nor a Lead may not go from one set of settings to another: it would lower a
        # destructive tool (tool_levels.config_refusal). Set by Athena, which knows each server's tools.
        self.level_refusal: Callable[[Config, Config], str | None] = lambda before, after: None

    # ----- reading ---------------------------------------------------------------------------------------------------

    def read_base(self) -> dict[str, Any]:
        if self.config_file is not None and self.config_file.is_file():
            loaded = yaml.safe_load(self.config_file.read_text()) or {}
            return loaded if isinstance(loaded, dict) else {}
        return copy.deepcopy(self._base_fallback)

    def read_override(self) -> dict[str, Any]:
        self._yaml_error = None
        if not self.override_file.is_file():
            return {}
        try:
            loaded = yaml.safe_load(self.override_file.read_text()) or {}
        except (yaml.YAMLError, OSError) as e:
            self._yaml_error = f"{self.override_file.name} couldn't be read, so it was left out: {e}"
            return {}
        return loaded if isinstance(loaded, dict) else {}

    def read_trusted(self) -> TrustRecord | None:
        """None without a record this Athena wrote: then every secret in the override counts as an Admin's."""
        try:
            return TrustRecord.load(self.trusted_file.read_text())
        except (OSError, ValueError):
            return None

    def read_override_text(self) -> str:
        return self.override_file.read_text() if self.override_file.is_file() else ""

    def enabled(self, over: dict[str, Any] | None = None) -> bool:
        return override_enabled(self.read_override() if over is None else over)

    def environ(self, changes: dict[str, str | None] | None = None) -> dict[str, str]:
        """The variables ${VAR}s resolve against: the process, then the dashboard's .env, then pending changes."""
        env = {**read_env_file(self.env_file), **os.environ}
        for k, v in (changes or {}).items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
        return env

    def merged_raw(self, over: dict[str, Any] | None = None, base: dict[str, Any] | None = None) -> dict[str, Any]:
        base = self.read_base() if base is None else base
        over = self.read_override() if over is None else over
        return merge_config(base, over) if over and self.enabled(over) else base

    def build(self, raw: dict[str, Any], env: dict[str, str] | None = None) -> Config:
        cfg = Config.model_validate(_interpolate(raw, self.environ() if env is None else env))
        if os.environ.get("ATHENA_DATABASE_URL"):
            cfg.database_url = os.environ["ATHENA_DATABASE_URL"]
        if os.environ.get("ATHENA_DATA_DIR"):  # as load_config does
            cfg.data_dir = os.environ["ATHENA_DATA_DIR"]
        return cfg

    def effective(self) -> Config:
        """What Athena would load now: athena.yaml with the override (athena.yaml alone if the override is broken)."""
        base, over = self.read_base(), self.read_override()
        try:
            cfg = self.build(self.merged_raw(over=over, base=base))
            self.error = self._yaml_error
            return cfg
        except ValueError as e:
            self.error = f"The override was left out: {first_error(e)}"
            return self.build(base)

    def base_config(self) -> Config:
        return self.build(self.read_base())

    def source(self, segs: list[Seg], *, over: dict[str, Any], base: dict[str, Any], wizard: set[str]) -> dict[str, Any]:
        """Where a setting's value comes from: dashboard · athena.yaml · environment · setup wizard · default."""
        ov = raw_get(over, segs) if over and self.enabled(over) else MISSING
        bv = raw_get(base, segs)
        top = segs[0] if segs else ""
        if ov is not MISSING and not (top in REPLACE_LISTS and ov == bv):
            return {"source": "environment" if has_ref(ov) and not str(ov).startswith("${" + ENV_PREFIX) else "dashboard",
                    "var": ref_name(ov), "overridden": True}
        if bv is not MISSING:
            return {"source": "environment" if has_ref(bv) else "athena.yaml", "var": ref_name(bv), "overridden": False}
        if pattern_of(segs) in wizard:
            return {"source": "setup wizard", "var": None, "overridden": False}
        return {"source": "default", "var": None, "overridden": False}

    # ----- the version the chat app watches ---------------------------------------------------------------------------

    def version(self) -> str:
        """Changes whenever athena.yaml, the override or a .env beside them changes."""
        files = [f for f in (self.config_file, self.override_file) if f is not None]
        envs = {f.parent / ".env" for f in files}
        stats = []
        for f in [*files, *sorted(envs)]:
            try:
                st = f.stat()
                stats.append((str(f), st.st_mtime_ns, st.st_size))
            except OSError:
                stats.append((str(f), 0, 0))
        key = tuple(stats)
        if self._version and self._version[0] == key:
            return self._version[1]
        h = hashlib.sha256()
        for f in files:
            h.update(f.read_bytes() if f.is_file() else b"")
            h.update(b"\0")
        h.update(repr([s[1:] for s in stats[len(files):]]).encode())
        digest = h.hexdigest()[:16]
        self._version = (key, digest)
        return digest

    def pending_restart(self) -> list[str]:
        """Top-level settings whose saved value differs from what this process started with (LIVE ones excepted)."""
        fresh = self.effective().model_dump(mode="json")
        return [k for k in Config.model_fields if k not in LIVE and fresh.get(k) != self.boot.get(k)]

    # ----- writing -----------------------------------------------------------------------------------------------------

    def check(self, over: dict[str, Any], env: dict[str, str | None] | None = None, *, by: str) -> str:
        """The role this person changes the settings with. Raises NotAllowed when that role may not leave the override
        like this (lead_refusal, level_refusal). Writes nothing."""
        role = self.role_of(by)
        if role is None:
            raise NotAllowed(GONE_WORDS)
        if role != "admin":  # as if the override were on: what an Admin turns on later is checked now
            base, current = self.read_base(), self.read_override()
            why = ENABLED_WORDS if self.enabled(current) != self.enabled(over) else lead_refusal(
                self._as_run(merge_config(base, current)), self._as_run(merge_config(base, over)), base, env, self.read_trusted())
            if why is None and not may_lower(role):
                why = self.level_refusal(self._if_on(current), self._if_on(over, env or {}))
            if why:
                raise NotAllowed(why)
        return role

    def _if_on(self, over: dict[str, Any], env: dict[str, str | None] | None = None) -> Config:
        """The settings Athena would run with this override switched on, as it reads them."""
        try:
            return self.build(self._as_run(merge_config(self.read_base(), over)), self.environ(env))
        except ValueError as e:
            if env is None:  # what is there now doesn't load, so athena.yaml alone runs
                return self.base_config()
            raise ConfigError(first_error(e), error_path(e)) from None

    def _as_run(self, tree: dict[str, Any]) -> dict[str, Any]:
        """These merged settings with the wizard's model, where nothing else sets one."""
        wizard = None if "model" in tree else self.wizard_model()
        return {**tree, "model": wizard} if wizard else tree

    def _take_over_wizard(self, over: dict[str, Any]) -> dict[str, str | None]:
        """The first model setting in the override switches the wizard's model off, so all of that model comes along: its
        settings into `over`, its key (returned) into .env, or the provider and key would change unasked."""
        merged = self.merged_raw(over=over)
        wizard = None if "model" in merged else self.wizard_model()
        if not wizard:
            return {}
        over["model"] = model = {k: v for k, v in wizard.items() if v is not None}
        key = self.environ().get(model.pop("api_key_env", ""))
        if not key:
            return {}
        model["api_key_env"] = provider_key_var(model["provider"])
        return {model["api_key_env"]: key}

    def write(self, over: dict[str, Any], env: dict[str, str | None] | None = None, *, by: str) -> int:
        """Validate the merged result, then write the override (and .env) atomically, keeping backups. Returns how many
        literal secrets moved from YAML into .env."""
        env = dict(env or {})
        over = copy.deepcopy(over)
        base, current, trusted = self.read_base(), self.read_override(), self.read_trusted()
        role = self.check(over, env, by=by)  # before secrets move to .env: they'd look like new ${VAR}s
        before = merge_config(base, current)
        asked = set(env)
        moved = self._externalize(over, env)
        over = _prune(over)
        self._keep_variables(over, env, asked, role)
        meta = over.get(DASHBOARD_KEY) if isinstance(over.get(DASHBOARD_KEY), dict) else {}
        meta = {"enabled": meta.get("enabled", True) is not False,
                "updated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "updated_by": str(by)}
        ordered = {DASHBOARD_KEY: meta}
        for name in Config.model_fields:
            if name in over:
                ordered[name] = over[name]
        unknown = sorted(k for k in over if k not in ordered)
        yaml_only = sorted(k for k in over if k in YAML_ONLY)
        if yaml_only:  # folders on the server the model may read: only whoever runs the install picks them
            raise ConfigError(f"{', '.join(yaml_only)} can only be set in athena.yaml", yaml_only[0])
        if unknown:
            raise ConfigError(f"unknown setting{'s' if len(unknown) > 1 else ''}: {', '.join(unknown)}")
        try:  # checked even while switched off, so turning it on can't break the next start
            self.build(merge_config(base, ordered), self.environ(env))
        except ValueError as e:
            raise ConfigError(first_error(e), error_path(e)) from None
        given = {k for k, v in env.items() if v is not None}
        # Without a record, what is in place now is what Athena already sends, and none of it is a Lead's.
        record = trusted or TrustRecord({k: rest for k, v in secret_pairs(before).items()
                                         if (rest := v - secret_pairs(base).get(k, set()))})
        record = record.after_save(before, merge_config(base, ordered), base, given, admin=role == "admin")
        self._backup(env_too=bool(env))
        # All before the override, so it never holds a secret the record knows nothing about. An Admin's record goes
        # first and a Lead's after their secret: whatever is cut short, no Admin's secret is on record as a Lead's.
        steps = [lambda: atomic_write(self.trusted_file, record.dump(), 0o600), lambda: self._write_env(env) if env else None]
        for step in steps if role == "admin" else reversed(steps):
            step()
        header = ("# Written by Athena's console (Settings → Configuration). Merged over athena.yaml when Athena starts;\n"
                  "# athena.yaml itself is never changed. Mappings merge, lists replace; connectors and mcp_servers merge\n"
                  "# by name ({name: x, _remove: true} drops one). Secrets aren't kept here: each ${VAR} is in the .env\n"
                  "# beside this file. Turn the whole file off with _dashboard: {enabled: false}.\n")
        body = yaml.safe_dump(ordered, sort_keys=False, allow_unicode=True, default_flow_style=False, width=120)
        atomic_write(self.override_file, header + body, 0o600)
        for k, v in env.items():  # this process sees them now; a restart reads the files again
            if v is None:
                if k.startswith(ENV_PREFIX):
                    os.environ.pop(k, None)
            else:
                os.environ[k] = v
                FILE_ENV.add(k)
        self.error = None
        self._version = None
        return moved

    def _externalize(self, over: dict[str, Any], env: dict[str, str | None]) -> int:
        """Literal values of secret fields move to .env; the override keeps ${VAR}."""
        moved = 0
        base = self.read_base()
        users, merged = variable_users(base, over), merge_config(base, over)

        def walk(node: Any, segs: list[Seg], top: str | None) -> None:
            nonlocal moved
            if isinstance(node, dict):
                kind = None
                if top == "connectors" and len(segs) == 2:  # its type may be in athena.yaml alone
                    item = raw_get(merged, segs)
                    kind = item.get("type") if isinstance(item, dict) else node.get("type")
                for k, v in list(node.items()):
                    here = [*segs, str(k)]
                    secret = isinstance(v, str) and v and not has_ref(v) and is_secret_path(here, kind)
                    if secret:
                        var = name = env_var_for(here)
                        n = 1
                        # Another secret is in it, or waits there for switching the model's provider back.
                        while var in env or users.get(var, set()) - {tuple(here)} or is_provider_key_var(var):
                            n += 1
                            var = f"{name}_{n}"
                        env[var] = v
                        node[k] = "${" + var + "}"
                        moved += 1
                    else:
                        walk(v, here, top)
            elif isinstance(node, list):
                for i, v in enumerate(node):
                    walk(v, [*segs, _entry(tuple(segs), i, v)], top)

        for top, value in over.items():
            if not top.startswith("_"):
                walk(value, [top], top)
        return moved

    def _keep_variables(self, over: dict[str, Any], env: dict[str, str | None], asked: set[str], role: str) -> None:
        """Before .env changes: a variable that another setting reads is neither overwritten nor removed. Installs from
        before each secret had a variable of its own may have two settings on one."""
        base = self.read_base()
        users = variable_users(base, over)
        provider = resolved(self._as_run(merge_config(base, over)), "model.provider")
        if role != "admin" and any(is_provider_key_var(var) and var != provider_key_var(str(provider)) for var in env):
            raise NotAllowed("Only Admins change the key kept for a model provider that isn't in use")
        for var in asked:
            if env.get(var) is None:
                continue
            places = users.get(var, set())
            own = [p for p in places if var == env_var_for(list(p)) or athena_named_key(path_str(list(p)), var, merge_config(base, over))]
            others = places - set(own[:1])
            # A model key several settings share by name is one key: an Admin replaces it for all of them.
            if others and not (role == "admin" and all(pattern_of(list(p)) in KEY_REFS for p in places)):
                where = ", ".join(sorted(path_str(list(p)) for p in others))
                raise NotAllowed(f"The variable {var} is also read by {where}: an Admin gives that one a secret of its own first")
        # A replaced secret has moved to its new variable: the old copy goes, unless something still reads it.
        now = ref_leaves(over)
        for segs, value in ref_leaves(self.read_override()).items():
            new = now.get(segs)
            if new is not None and new != value and any(env.get(v) for v in _refs(new)):
                for var in _refs(value):
                    if var.startswith(ENV_PREFIX):
                        env.setdefault(var, None)
        for var in [v for v, value in env.items() if value is None and v in users]:
            env.pop(var)

    def _backup(self, *, env_too: bool) -> None:
        folder = self.override_file.parent / BACKUPS
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        for src, wanted in ((self.override_file, True), (self.env_file, env_too)):
            if wanted and src.is_file():
                folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                dest = folder / f"{src.name}.{stamp}"
                shutil.copyfile(src, dest)
                os.chmod(dest, 0o600)
                for old in sorted(folder.glob(f"{src.name}.*"))[:-KEEP_BACKUPS]:
                    old.unlink(missing_ok=True)

    def backups(self) -> list[Path]:
        folder = self.override_file.parent / BACKUPS
        return sorted(folder.glob(f"{self.override_file.name}.*"), reverse=True) if folder.is_dir() else []

    def _write_env(self, changes: dict[str, str | None]) -> None:
        text = self.env_file.read_text() if self.env_file.is_file() else ""
        lines = text.removesuffix("\n").split("\n") if text else []  # as read_env_file splits them
        out, done = [], set()
        for line in lines:
            m = _ENV_LINE.match(line)
            key = m.group(1) if m and not line.lstrip().startswith("#") else None
            if key in changes:
                if key in done:
                    continue
                done.add(key)
                if changes[key] is not None:
                    out.append(f"{key}={quote_env(str(changes[key]))}")
                continue
            out.append(line)
        new = [k for k, v in changes.items() if k not in done and v is not None]
        if new:
            marker = "# Athena console secrets (Settings → Configuration)"
            if marker not in out:
                if out and out[-1].strip():
                    out.append("")
                out.append(marker)
            out += [f"{k}={quote_env(str(changes[k]))}" for k in new]
        atomic_write(self.env_file, "\n".join(out) + "\n", 0o600)

    # ----- what a page does ------------------------------------------------------------------------------------------

    def set_values(self, values: dict[str, Any], *, by: str, env: dict[str, str | None] | None = None,
                   over: dict[str, Any] | None = None) -> list[str]:
        """Set settings (path → JSON-like value), each written only where it differs from athena.yaml. Returns the
        paths that changed."""
        over, changed, kept = self._with_values(values, over)
        if changed or env:
            self.write(over, {**kept, **(env or {})}, by=by)
        return changed

    def plan_values(self, values: dict[str, Any], *, by: str, env: dict[str, str | None] | None = None) -> list[str]:
        """What set_values would change, or its NotAllowed, without writing: asked before someone is offered a change."""
        over, changed, kept = self._with_values(values)
        if changed:
            self.check(over, {**kept, **(env or {})}, by=by)
        return changed

    def _with_values(self, values: dict[str, Any], over: dict[str, Any] | None = None
                     ) -> tuple[dict[str, Any], list[str], dict[str, str | None]]:
        """The override with these settings, the paths that change, and the wizard's key when its model comes along."""
        over = copy.deepcopy(self.read_override() if over is None else over)
        if not self.enabled(over):
            raise ConfigError("Dashboard changes are off: turn on \"Overrides athena.yaml\" first")
        base_raw = self.read_base()
        eff = self.effective().model_dump(mode="json")
        base = self.base_config().model_dump(mode="json")
        eff_raw = self.merged_raw(over=over, base=base_raw)
        eff["model"] = {**eff["model"], **(self._as_run(eff_raw).get("model") or {} if "model" not in eff_raw else {})}
        changed: list[str] = []
        kept: dict[str, str | None] = {}
        for path, value in values.items():
            segs = parse_path(path)
            # Compared as written too: yaml fields come back with their ${VAR}s, not the values filled in.
            if value == raw_get(eff, segs) or value == raw_get(eff_raw, segs):
                continue
            changed.append(path)
            if segs[0] == "model":
                kept.update(self._take_over_wizard(over))
            if value in (raw_get(base, segs), raw_get(base_raw, segs)) and not (
                    segs[0] == "model" and self.wizard_model()):  # said out loud, or the wizard's would come back
                # athena.yaml (or the default) says the same
                _delete(over, segs, base_raw)
            else:
                _set(over, segs, value, self.merged_raw(over=over, base=base_raw))
        return over, changed, kept

    def reset(self, path: str, *, by: str) -> None:
        """Back to athena.yaml's value (or the default): the override forgets the setting, and its secret."""
        over = self.read_override()
        segs = parse_path(path)
        old = raw_get(over, segs)
        _delete(over, segs, self.read_base())
        self.write(over, {var: None for var in _refs(old) if var.startswith(ENV_PREFIX)}, by=by)

    def reset_section(self, key: str, *, by: str) -> None:
        over = self.read_override()
        env: dict[str, str | None] = {}
        for spec in section(key)["fields"]:
            top = spec.path.split(".")[0]
            for var in _refs(over.get(top)):
                if var.startswith(ENV_PREFIX):
                    env[var] = None
            over.pop(top, None)
        self.write(over, env, by=by)

    def set_secret(self, path: str, value: str | None, *, by: str) -> None:
        """Replace (value) or clear (None) a secret: the value goes to .env, the override names it."""
        segs = parse_path(path)
        item = raw_get(self.merged_raw(), segs[:2]) if segs[0] == "connectors" else None
        if not is_secret_path(segs, item.get("type") if isinstance(item, dict) else None):
            raise ConfigError(f"{path} isn't a secret")
        if not is_setting(segs):
            raise ConfigError(f"no such setting: {path}")
        var = env_var_for(segs)
        over = self.read_override()
        if value is None:  # an older save may have kept it under another name than today's
            old = _refs(raw_get(over, segs))
            self.set_values({path: ""}, by=by, env={v: None for v in (var, *old) if v.startswith(ENV_PREFIX)}, over=over)
            return
        if not value.strip():
            raise ConfigError("enter the new value, or use Clear")
        _set(over, segs, "${" + var + "}", self.merged_raw(over=over))
        self.write(over, {var: value.strip()}, by=by)

    def set_key(self, path: str, value: str, *, by: str) -> str:
        """A key for a field naming its env variable (model.api_key_env…): stored in .env, the field names it."""
        segs = parse_path(path)
        if pattern_of(segs) not in KEY_REFS:
            raise ConfigError(f"{path} doesn't hold a key")
        if not value.strip():
            raise ConfigError("enter the key")
        var = env_var_for([*segs[:-1], str(segs[-1]).removesuffix("_env")])
        over = self.read_override()
        if segs[0] == "model":
            self._take_over_wizard(over)  # without its key: this one replaces it
        _set(over, segs, var, self.merged_raw(over=over))
        self.write(over, {var: value.strip()}, by=by)
        return var

    def save_model(self, *, provider: str, name: str = "", base_url: str = "", api_key: str = "", by: str) -> list[str]:
        """The setup wizard's brain step: provider, model, endpoint and key, as an override of athena.yaml's `model:`.
        A new key goes to .env (one variable per provider, so switching back keeps it). "none" = supervisor only."""
        from .setup import PROVIDERS

        if provider != "none" and provider not in PROVIDERS:
            raise ConfigError(f"provider must be one of: {', '.join([*PROVIDERS, 'none'])}")
        eff = self.effective().model_dump(mode="json")["model"]
        if "model" not in (merged := self.merged_raw()):
            eff.update(self._as_run(merged).get("model") or {})
        base = self.base_config().model_dump(mode="json")["model"]
        values: dict[str, Any] = {"model.provider": provider}
        env: dict[str, str | None] = {}
        if provider != "none":
            info, switching = PROVIDERS[provider], provider != eff["provider"]
            values["model.name"] = name.strip() or None
            if info.get("base_url"):
                if not base_url.strip().startswith(("http://", "https://")):
                    raise ConfigError("enter the endpoint's URL, such as http://localhost:11434/v1", "model.base_url")
                values["model.base_url"] = base_url.strip()
            elif switching:  # an endpoint belongs to the provider it was written for
                values["model.base_url"] = base["base_url"] if base["provider"] == provider else None
            var = provider_key_var(provider)
            stored = self.environ()
            if api_key.strip():
                env[var] = api_key.strip()
                values["model.api_key_env"] = var
            elif switching:
                values["model.api_key_env"] = var if stored.get(var) else (
                    base["api_key_env"] if base["provider"] == provider else None)
            key_env = values.get("model.api_key_env", eff["api_key_env"]) or PROVIDER_KEY_ENV.get(provider)
            if info["key"] and not (env.get(var) or (key_env and self.environ(env).get(key_env))):
                self.plan_values(values, by=by, env=env)  # someone who may not choose this provider hears that first
                raise ConfigError(f"{info['label']} needs an API key", "model.api_key_env")
        return self.set_values(values, env=env, by=by) or (list(env) and ["model.api_key_env"])

    def key_status(self, segs: list[Seg], cfg: Config | None = None) -> dict[str, Any]:
        """Whether the key a KEY_REFS field points at is set (in the environment or the dashboard's .env)."""
        eff = (cfg or self.effective()).model_dump(mode="json")
        name = raw_get(eff, segs)
        provider = raw_get(eff, segs[:-1] + ["provider"]) if segs[-1] == "api_key_env" else MISSING
        if provider in (None, MISSING) and segs[0] == "models":
            provider = eff["model"]["provider"]
        default = PROVIDER_KEY_ENV.get(provider) if isinstance(provider, str) else None
        if segs[0] == "techwatch":
            default = None
        var = name if isinstance(name, str) and name else default
        env = self.environ()
        return {"var": var, "set": bool(var and env.get(var)), "dashboard": bool(var and var.startswith(ENV_PREFIX))}

    def set_enabled(self, on: bool, *, by: str) -> None:
        over = self.read_override()
        meta = over.get(DASHBOARD_KEY) if isinstance(over.get(DASHBOARD_KEY), dict) else {}
        over[DASHBOARD_KEY] = {**meta, "enabled": bool(on)}
        self.write(over, by=by)

    def save_raw(self, text: str, *, by: str) -> int:
        try:
            loaded = yaml.safe_load(text) if text.strip() else {}
        except yaml.YAMLError as e:
            mark = getattr(e, "problem_mark", None)
            raise ConfigError(f"That isn't valid YAML{f' (line {mark.line + 1})' if mark else ''}") from None
        if not isinstance(loaded, dict):
            raise ConfigError("The override must be a mapping of settings, like athena.yaml")
        loaded.setdefault(DASHBOARD_KEY, {"enabled": self.enabled()})
        return self.write(loaded, by=by)

    def add_item(self, top: str, item: dict[str, Any], *, by: str) -> None:
        if top not in ITEM_FIELD:
            raise ConfigError(f"{top} has no items")
        key_field = ITEM_FIELD[top]
        key = item_key(item, key_field)
        if not key:
            raise ConfigError(f"give it a {key_field}")
        eff = self.merged_raw()
        if any(item_key(x, key_field) == key for x in eff.get(top) or []):
            raise ConfigError(f"there is already one named {key}")
        over = self.read_override()
        if top in REPLACE_LISTS:
            over[top] = [*copy.deepcopy(eff.get(top) or []), item]
        else:
            patches = [p for p in over.get(top) or [] if item_key(p, key_field) != key]
            over[top] = [*patches, item]
        self.write(over, by=by)

    def remove_item(self, top: str, key: str, *, by: str) -> None:
        if top not in ITEM_FIELD:
            raise ConfigError(f"{top} has no items")
        key_field = ITEM_FIELD[top]
        over = self.read_override()
        base = self.read_base()
        if top in REPLACE_LISTS:
            over[top] = [x for x in copy.deepcopy(self.merged_raw(over=over, base=base).get(top) or [])
                         if item_key(x, key_field) != key]
            if over[top] == (base.get(top) or []):
                over.pop(top)
        else:
            patches = [p for p in over.get(top) or [] if item_key(p, key_field) != key]
            if any(item_key(x, key_field) == key for x in base.get(top) or []):
                patches.append({key_field: key, REMOVE_KEY: True})
            over[top] = patches
        self.write(over, by=by)

    # ----- applying ----------------------------------------------------------------------------------------------------

    def apply_live(self, athena: Athena, before: dict[str, Any]) -> list[str]:
        """Copy LIVE settings that the last write changed into the running Athena. Returns their names."""
        after_cfg = self.effective()
        after = after_cfg.model_dump(mode="json")
        raw = self.merged_raw()
        cfg = athena.config
        changed = [k for k in LIVE if before.get(k) != after.get(k)]
        # The wizard's model was running, which neither `before` nor `after` shows, and something took its place.
        if athena.setup is not None and athena.setup.runs_wizard_model and "model" not in changed and (
                "model" in raw or not self.wizard_model()):
            changed.append("model")
        for key in changed:
            setattr(cfg, key, copy.deepcopy(getattr(after_cfg, key)))
            if key not in raw:  # not set anywhere: the wizard's own value may apply again
                cfg.__pydantic_fields_set__.discard(key)
        if athena.setup is not None and changed:
            athena.setup.adopt(changed)
            athena.setup.apply()
        if changed:
            from .brain import Brain

            athena.brain = Brain(cfg, athena.toolbox, athena.db, None)
        return changed


def first_error(e: Exception) -> str:
    errors = getattr(e, "errors", None)
    if callable(errors):
        try:
            first = errors()[0]
            loc = ".".join(str(x) for x in first.get("loc", ()) if x != "__root__")
            msg = str(first.get("msg", "")).removeprefix("Value error, ")
            return f"{loc}: {msg}" if loc else msg
        except Exception:  # noqa: BLE001  (fall back to the plain message)
            pass
    return str(e).splitlines()[0]


def error_path(e: Exception) -> str | None:
    errors = getattr(e, "errors", None)
    if callable(errors):
        try:
            loc = errors()[0].get("loc", ())
            return ".".join(str(x) for x in loc if isinstance(x, str)) or None
        except Exception:  # noqa: BLE001
            return None
    return None


def _refs(value: Any) -> list[str]:
    if isinstance(value, str):
        return [m.group(1) for m in REF.finditer(value)]
    if isinstance(value, dict):
        return [v for x in value.values() for v in _refs(x)]
    if isinstance(value, list):
        return [v for x in value for v in _refs(x)]
    return []


def _prune(node: Any) -> Any:
    """Drop empty mappings the editing left behind (an empty list or "" is a real value and stays)."""
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            v = _prune(v)
            if isinstance(v, dict) and not v and k != DASHBOARD_KEY:
                continue
            out[k] = v
        return out
    if isinstance(node, list):
        return [_prune(v) for v in node]
    return node


def _set(over: dict[str, Any], segs: list[Seg], value: Any, effective_raw: dict[str, Any]) -> None:
    top = str(segs[0])
    if top in REPLACE_LISTS and len(segs) > 1:
        if top not in over:
            over[top] = copy.deepcopy(effective_raw.get(top) or [])
        node: Any = over
    elif top in KEYED_LISTS and len(segs) > 1:
        patches = over.setdefault(top, [])
        key = segs[1].key if isinstance(segs[1], Item) else str(segs[1])
        patch = next((p for p in patches if item_key(p, KEYED_LISTS[top]) == key), None)
        if patch is None:
            patch = {KEYED_LISTS[top]: key}
            patches.append(patch)
        _set_in(patch, segs[2:], value)
        return
    else:
        node = over
    _set_in(node, segs, value, top)


def _set_in(node: Any, segs: list[Seg], value: Any, top: str | None = None) -> None:
    for i, seg in enumerate(segs):
        last = i == len(segs) - 1
        if isinstance(seg, Item):
            field_name = ITEM_FIELD.get(top or "", "name")
            found = next((x for x in node if item_key(x, field_name) == seg.key), None) if isinstance(node, list) else None
            if found is None:
                raise ConfigError(f"no item {seg.key}")
            node = found
            continue
        if last:
            node[seg] = value
        else:
            if not isinstance(node.get(seg), (dict, list)):
                node[seg] = {}
            node = node[seg]


def _delete(over: dict[str, Any], segs: list[Seg], base_raw: dict[str, Any]) -> None:
    top = str(segs[0])
    if top in REPLACE_LISTS and len(segs) > 1:
        if top not in over:
            return
        item = raw_get(over, segs[:2])
        base_item = raw_get(base_raw, segs[:2])
        if isinstance(item, dict) and len(segs) > 2:
            base_value = raw_get(base_item, segs[2:]) if isinstance(base_item, dict) else MISSING
            parent = raw_get(item, segs[2:-1]) if len(segs) > 3 else item
            if isinstance(parent, dict):
                if base_value is MISSING:
                    parent.pop(str(segs[-1]), None)
                else:
                    parent[str(segs[-1])] = copy.deepcopy(base_value)
        if over[top] == (base_raw.get(top) or []):
            over.pop(top)
        return
    if top in KEYED_LISTS and len(segs) > 1:
        key = segs[1].key if isinstance(segs[1], Item) else str(segs[1])
        patches = over.get(top) or []
        for patch in patches:
            if item_key(patch, KEYED_LISTS[top]) == key:
                if len(segs) == 2:
                    patches.remove(patch)
                else:
                    _pop_in(patch, segs[2:])
                    if set(patch) <= {KEYED_LISTS[top], "type"}:
                        patches.remove(patch)
                break
        if not patches:
            over.pop(top, None)
        return
    _pop_in(over, segs)


def _pop_in(node: dict[str, Any], segs: list[Seg]) -> None:
    trail = []
    for seg in segs[:-1]:
        if not isinstance(node, dict) or seg not in node:
            return
        trail.append((node, seg))
        node = node[seg]
    if isinstance(node, dict):
        node.pop(str(segs[-1]), None)
    for parent, seg in reversed(trail):
        if parent[seg] == {}:
            parent.pop(seg)


def features_view(cfg: Config) -> list[dict[str, Any]]:
    return [{"name": n, "desc": d, "on": bool(cfg.features.get(n))} for n, d in FEATURES.items()]
