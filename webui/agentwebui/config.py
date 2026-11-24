"""Settings from the environment and a `.env` file. The environment wins over the file.

Models:  PROVIDER_<ID>_URL, PROVIDER_<ID>_KEY, PROVIDER_<ID>_MODELS (comma list; else asked from <url>/models),
         PROVIDER_<ID>_NAME, PROVIDER_<ID>_LOCAL (true or false: whether its models are local, in place of the check)
Agents:  AGENT_<ID>_COMMAND (an ACP agent's command line), AGENT_<ID>_NAME, AGENT_<ID>_CWD, AGENT_<ID>_MODEL,
         AGENT_<ID>_MODELS (comma list; the only models the page offers for that agent),
         AGENT_<ID>_PEOPLE (AUTH_MODE=athena: comma list of account ids or emails; only they see and use the agent).
         {person} in AGENT_<ID>_COMMAND or _CWD: each person gets a process of their own, with their account id there
Files:   FILES_ROOTS (folders the file manager may open and agents may work in; else WORKSPACE_DIR and agent folders)
Athena:  ATHENA_URL, ATHENA_REVIEWER, ATHENA_REVIEWER_TOKEN (the dashboard's bridge to Athena's reviewer API),
         AUTH_MODE=athena (people sign in with their own Athena accounts; see athena_auth.py), ATHENA_CONSOLE_URL,
         ATHENA_CONSOLE_COOKIE (Athena's console on this same host: one sign-in for both),
         PRODUCTS_DIR (a folder per Athena product; default <WORKSPACE_DIR>/products, `off` for none; product_folders.py)
A value may name another variable as ${NAME}, so keys can stay in the shell environment.
"""
from __future__ import annotations

import ipaddress
import os
import re
import shlex
from dataclasses import dataclass, field, replace
from pathlib import Path

ID = re.compile(r"^(PROVIDER|AGENT)_([A-Z0-9]+)_([A-Z]+)$")
SETTINGS_LIKE_IDS = {"AGENT_IDLE_MINUTES"}  # shaped like an agent key, but a server setting
VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
PERSON = "{person}"  # in AGENT_<ID>_COMMAND or _CWD: the signed-in person's account id (Agent.per_person)
PERSON_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@+-]{0,99}")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Provider:
    id: str
    name: str
    url: str
    key: str = ""
    models: tuple[str, ...] = ()
    local: bool | None = None  # PROVIDER_<ID>_LOCAL; None: decided by `locality`


@dataclass(frozen=True)
class Agent:
    id: str
    name: str
    command: tuple[str, ...]
    cwd: str
    model: str = ""  # the model a new chat starts on when the browser has no choice saved
    models: tuple[str, ...] = ()  # when set, the only models the page offers, whatever the agent lists
    people: tuple[str, ...] = ()  # AGENT_<ID>_PEOPLE: account ids or emails (lowercase); empty: everyone

    @property
    def per_person(self) -> bool:
        """{person} in its command or folder: one process per person, each started with their own account id."""
        return any(PERSON in part for part in (*self.command, self.cwd))

    def for_person(self, person: str) -> Agent:
        """This agent as one person runs it: {person} filled in. Only a plain account id (PERSON_ID) goes in."""
        if not PERSON_ID.fullmatch(person) or person in (".", ".."):
            raise ValueError(f"not an account id: {person!r}")
        return replace(self, command=tuple(part.replace(PERSON, person) for part in self.command),
                       cwd=self.cwd.replace(PERSON, person))

    def allows(self, person: str | None, email: str = "") -> bool:
        """Whether this person sees and may use it: anyone when AGENT_<ID>_PEOPLE is empty, else the people it names."""
        if not self.people:
            return True
        return bool(person) and (person.lower() in self.people or (bool(email) and email.strip().lower() in self.people))


@dataclass(frozen=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 3000
    data_dir: Path = Path("data")
    password: str = ""
    login_email: str = ""  # when set, signing in asks for this email as well as PASSWORD
    user_name: str = ""
    system_prompt: str = ""
    workspace: str = ""
    agent_idle_minutes: float = 10
    providers: tuple[Provider, ...] = ()
    agents: tuple[Agent, ...] = field(default_factory=tuple)
    files_roots: tuple[str, ...] = ()
    trust_proxy: bool = False
    notify_webhook: str = ""
    rich_replies: bool = True
    upload_mb: int = 25
    brand_name: str = "AgentWebUI"
    brand_logo: str = ""
    brand_greeting: str = ""
    brand_accent: str = ""
    brand_theme: str = ""
    embed_secret: str = ""  # signs the one-time links that let a page that frames this one sign the browser in
    frame_ancestors: tuple[str, ...] = ()  # pages that may show this one in a frame; else only this server
    lock_model: bool = False  # the agent's model is set in .env, not in the page
    lock_folder: bool = False  # agent chats always work in the agent's folder
    athena_url: str = ""  # Athena's base URL; set, the page shows the Athena dashboard (see athena.py)
    athena_reviewer: str = "lead"  # the Athena reviewer the dashboard acts as
    athena_reviewer_token: str = ""
    auth_mode: str = "password"  # password: PASSWORD (and LOGIN_EMAIL); athena: each person's Athena account
    athena_console_url: str = ""  # where the account menu's "Open console" goes, in athena mode
    athena_console_cookie: str = ""  # athena mode, console on this host: also set Athena's own session cookie (athena_session)
    products_dir: str = ""  # where each Athena product gets its folder (product_folders.py); "" for none

    @property
    def protected(self) -> bool:
        """Whether people must sign in: with PASSWORD, or with an Athena account."""
        return bool(self.password) or self.auth_mode == "athena"

    def provider(self, provider_id: str) -> Provider | None:
        return next((p for p in self.providers if p.id == provider_id), None)

    def agent(self, agent_id: str) -> Agent | None:
        return next((a for a in self.agents if a.id == agent_id), None)

    @property
    def roots(self) -> tuple[str, ...]:
        """Where the file manager may look and agents may work: FILES_ROOTS, or the folders .env already names. The
        products' folders (PRODUCTS_DIR) are always among them."""
        found: list[str] = list(self.files_roots)
        if not found:
            for folder in (self.workspace, *(a.cwd for a in self.agents if not a.per_person)):
                if folder and folder not in found:
                    found.append(folder)
        if self.products_dir and not any(_inside(self.products_dir, root) for root in found):
            found.append(self.products_dir)
        return tuple(found)

    def allowed(self, path: str) -> bool:
        return any(_inside(path, root) for root in self.roots)


def _inside(path: str, root: str) -> bool:
    resolved, top = Path(path).resolve(), Path(root).resolve()
    return resolved == top or top in resolved.parents


def read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].rstrip()
        values[key.strip()] = value
    return values


def load(env_file: Path | None = None, environ: dict[str, str] | None = None) -> Settings:
    env = read_env_file(env_file or Path(os.environ.get("AWL_ENV_FILE", ".env")))
    env.update(os.environ if environ is None else environ)
    env = {key: VARIABLE.sub(lambda m: env.get(m[1], ""), value) for key, value in env.items()}  # ${NAME}

    groups: dict[tuple[str, str], dict[str, str]] = {}
    for key, value in env.items():
        match = ID.match(key)
        if match and key not in SETTINGS_LIKE_IDS:
            groups.setdefault((match[1], match[2].lower()), {})[match[3]] = value

    workspace = env.get("WORKSPACE_DIR", "") or str(Path.home())
    providers, agents = [], []
    for (kind, ident), values in sorted(groups.items()):
        if kind == "PROVIDER":
            url = values.get("URL", "").rstrip("/")
            if not url:
                raise ConfigError(f"PROVIDER_{ident.upper()}_URL is missing")
            models = tuple(m.strip() for m in values.get("MODELS", "").split(",") if m.strip())
            local = values.get("LOCAL", "").strip().lower()
            if local and local not in ("1", "true", "yes", "on", "0", "false", "no", "off"):
                raise ConfigError(f"PROVIDER_{ident.upper()}_LOCAL takes true or false, not {values['LOCAL']!r}")
            providers.append(Provider(ident, values.get("NAME") or ident, url, values.get("KEY", ""), models,
                                      _yes(local) if local else None))
        else:
            command = tuple(shlex.split(values.get("COMMAND", "")))
            if not command:
                raise ConfigError(f"AGENT_{ident.upper()}_COMMAND is missing")
            models = tuple(m.strip() for m in values.get("MODELS", "").split(",") if m.strip())
            people = tuple(p.strip().lower() for p in values.get("PEOPLE", "").split(",") if p.strip())
            agents.append(Agent(ident, values.get("NAME") or ident, command,
                                os.path.expanduser(values.get("CWD") or workspace), values.get("MODEL", ""), models,
                                people))

    try:
        port = int(env.get("PORT", "3000"))
        idle = float(env.get("AGENT_IDLE_MINUTES", "10"))
        upload_mb = int(env.get("UPLOAD_MB", "25"))
    except ValueError as exc:
        raise ConfigError(f"not a number: {exc}") from None
    roots = tuple(str(Path(os.path.expanduser(r.strip())).resolve())
                  for r in env.get("FILES_ROOTS", "").split(",") if r.strip())
    athena_url = env.get("ATHENA_URL", "").strip().rstrip("/")
    products_dir = env.get("PRODUCTS_DIR", "").strip()
    if not athena_url or products_dir.lower() in ("off", "none", "false", "no", "0"):
        products_dir = ""  # no Athena, no products
    else:  # each of Athena's products in a folder of its own, inside the workspace unless PRODUCTS_DIR says
        products_dir = str(Path(os.path.expanduser(products_dir or str(Path(workspace) / "products"))).resolve())
    settings = Settings(
        host=env.get("HOST", "127.0.0.1"), port=port, data_dir=Path(env.get("DATA_DIR", "data")),
        password=env.get("PASSWORD", ""), login_email=env.get("LOGIN_EMAIL", "").strip().lower(), user_name=env.get("USER_NAME", "").strip()[:60],
        system_prompt=env.get("SYSTEM_PROMPT", ""),
        workspace=os.path.expanduser(workspace), agent_idle_minutes=idle,
        providers=tuple(providers), agents=tuple(agents), files_roots=roots,
        trust_proxy=_yes(env.get("TRUST_PROXY", "")), notify_webhook=env.get("NOTIFY_WEBHOOK", "").strip(),
        rich_replies=_yes(env.get("RICH_REPLIES", "true")), upload_mb=max(upload_mb, 1),
        brand_name=env.get("BRAND_NAME", "").strip()[:40] or "AgentWebUI", brand_logo=env.get("BRAND_LOGO", "").strip(),
        brand_greeting=env.get("BRAND_GREETING", "").strip()[:120], brand_accent=env.get("BRAND_ACCENT", "").strip(),
        brand_theme=env.get("BRAND_THEME", "").strip(),
        embed_secret=env.get("EMBED_SECRET", "").strip(),
        frame_ancestors=tuple(env.get("FRAME_ANCESTORS", "").split()),
        lock_model=_yes(env.get("LOCK_MODEL", "")), lock_folder=_yes(env.get("LOCK_FOLDER", "")),
        athena_url=athena_url, products_dir=products_dir,
        athena_reviewer=env.get("ATHENA_REVIEWER", "").strip() or "lead",
        athena_reviewer_token=env.get("ATHENA_REVIEWER_TOKEN", "").strip(),
        auth_mode=env.get("AUTH_MODE", "").strip().lower() or "password",
        athena_console_url=env.get("ATHENA_CONSOLE_URL", "").strip(),
        athena_console_cookie=env.get("ATHENA_CONSOLE_COOKIE", "").strip())
    if settings.auth_mode not in ("password", "athena"):
        raise ConfigError(f"AUTH_MODE takes password or athena, not {settings.auth_mode!r}")
    athena_mode = settings.auth_mode == "athena"
    if athena_mode and not settings.athena_url:
        raise ConfigError("AUTH_MODE=athena signs people in with their Athena accounts, so it needs ATHENA_URL")
    for agent in settings.agents:
        if (agent.per_person or agent.people) and not athena_mode:
            raise ConfigError(f"AGENT_{agent.id.upper()}_PEOPLE and {{person}} name Athena accounts, so they need "
                              "AUTH_MODE=athena")
    if settings.athena_console_cookie and not athena_mode:
        raise ConfigError("ATHENA_CONSOLE_COOKIE shares an Athena session, so it needs AUTH_MODE=athena")
    if settings.athena_console_cookie and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", settings.athena_console_cookie):
        raise ConfigError("ATHENA_CONSOLE_COOKIE is a cookie name, such as athena_session")
    if athena_mode and settings.embed_secret:
        raise ConfigError("EMBED_SECRET's one-time links sign in with PASSWORD, so they need AUTH_MODE=password")
    if settings.athena_console_url and not settings.athena_console_url.startswith(("https://", "http://")):
        raise ConfigError(f"ATHENA_CONSOLE_URL takes a full address, not {settings.athena_console_url!r}")
    if not settings.protected and not is_loopback(settings.host):
        raise ConfigError(f"HOST={settings.host} is reachable from other machines: set PASSWORD in .env")
    if settings.login_email and not settings.password:
        raise ConfigError("LOGIN_EMAIL is asked for together with PASSWORD, so it needs PASSWORD too")
    if settings.embed_secret and not settings.password:
        raise ConfigError("EMBED_SECRET signs browsers in, so it needs PASSWORD too")
    if settings.embed_secret and len(settings.embed_secret) < 32:
        raise ConfigError("EMBED_SECRET is too short: use at least 32 characters")
    bad = [a for a in settings.frame_ancestors if not a.startswith(("https://", "http://"))]
    if bad:
        raise ConfigError(f"FRAME_ANCESTORS takes full origins like https://app.example.com, not {bad[0]!r}")
    if settings.athena_url and not settings.athena_url.startswith(("https://", "http://")):
        raise ConfigError(f"ATHENA_URL takes a full address like http://athena:8088, not {settings.athena_url!r}")
    if settings.athena_url and not settings.athena_reviewer_token and not athena_mode:
        raise ConfigError("ATHENA_URL signs in to Athena as ATHENA_REVIEWER, so it needs ATHENA_REVIEWER_TOKEN too")
    return settings


def _yes(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "yes", "on")


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False
