"""A person's own Antigravity: Google's `agy` CLI, driven over the Agent Client Protocol (`agy acp`), the way T3 Code
drives it. Only ever a person's own AI (ai_connections.py), never the team's model: each run uses that person's own
Google sign-in, kept by agy itself in their GEMINI_HOME (<data_dir>/ai/<user>/antigravity), which Athena never reads.

One run is one `agy acp` process with:
- the person's GEMINI_HOME and a clean environment (ai_connections.run_env), so the server's own Google keys can't
  stand in;
- an empty temporary working folder, and the run's time limit;
- one session and one prompt turn, in agy's `default` mode, where agy asks before every action (a session that is
  in another mode and won't switch back isn't run);
- only Athena's MCP server (`athena mcp-serve`, a proxy to the run's bridge) in the person's config/mcp_config.json;
- agy's own permission rules in the person's antigravity-cli/settings.json, rewritten before every run: commands,
  files, the web and the browser denied, Athena's MCP tools asked about, never "always proceed".

agy asks before every action, and Athena answers each request itself: a call to one of the `athena` server's tools is
allowed once (Athena's own gate then decides, so L3+ actions still become drafts for approval); anything else (a
command, a file, the web, another MCP server) is refused and the run stops, as Codex's runs stop on a command. agy
lets itself read and write files in its working folder without asking, so any tool call it reports that isn't
Athena's (or agy thinking) stops the run too, asked or not.

agy reads mcp_config.json from the person's folder, so two runs for one person can't each have their own: a person's
runs take turns (a lock file in their folder, held across processes). Each person's runs are their own and short.

As the claim checker (verification.py, `checker`) it has no tools at all: mcp_config.json lists no server, agy's own
rules deny MCP tools too, every permission request is refused, and any tool call but thinking stops the check with
CheckerUsedTool ("the checker tried to use a tool"), as for Claude Code and Codex. Its model and thinking level are
the person's claim-check settings, set on the session when agy offers them.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlsplit

from .base import BrainUnavailable, ProviderError, RunRequest, RunResult
from .cli import AGY_FOLDER, MCP_SERVER_NAME, CheckerUsedTool, CliProvider

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows: Athena's servers are Linux or macOS
    fcntl = None  # type: ignore[assignment]

log = logging.getLogger("athena.providers.antigravity")

MCP_CONFIG = Path("config") / "mcp_config.json"  # the MCP servers agy loads, inside GEMINI_HOME
HOOKS = Path("config") / "hooks.json"  # never in a person's folder: a hook runs a command
TOKEN_FILE = Path("antigravity-acp") / "acp_token.json"  # agy's own sign-in file; Athena only checks it exists
SETTINGS_FILE = Path("antigravity-acp") / "settings.json"  # which sign-in agy uses: the person's Google account
# agy's own permission rules (antigravity.google/docs/permissions: ~/.gemini/antigravity-cli/settings.json, so here
# inside GEMINI_HOME). A second lock behind Athena's answers: if Athena's answers ever had a gap, agy itself refuses.
PERMISSIONS_FILE = Path("antigravity-cli") / "settings.json"
PERMISSIONS = {
    "permissions": {
        "allow": [],
        # Deny beats Ask beats Allow, so a command, a file, a web page or the browser is never even asked about.
        "deny": ["command(*)", "unsandboxed(*)", "read_file(*)", "write_file(*)", "read_url(*)", "execute_url(*)",
                 "download_url(*)"],
        "ask": [f"mcp({MCP_SERVER_NAME}/*)"],
    },
    "toolPermission": "request-review",  # ask before acting; never "always-proceed"
    "agentMode": "",  # agy's `default` mode, not `auto`
}
# The claim checker's rules: no MCP tool either (it has no MCP server to ask about).
CHECKER_PERMISSIONS = {**PERMISSIONS, "permissions": {"allow": [], "ask": [], "deny": [
    "command(*)", "unsandboxed(*)", "read_file(*)", "write_file(*)", "read_url(*)", "execute_url(*)", "download_url(*)", "mcp(*)"]}}
LOADED_DIR = Path("antigravity-acp") / "mcp"  # agy rewrites <server>/ in here once a server lists its tools
LOCK_FILE = ".athena-run.lock"
MCP_WAIT_SECONDS = 5.0  # agy loads MCP servers after the session starts; a prompt sent at once may miss their tools
TEST_PROMPT = "Reply with the single word OK."
PROTOCOL_VERSION = 1
# A sign-in agy doesn't have: "authentication required", or (agy 1.5) an internal error about a browser.
SIGNED_OUT_CODE = -32000
NO_BROWSER = "no browser is available here"
COMMAND_REFUSED = ("Antigravity tried to use one of its own tools (a command, a file or the web) on the Athena server, "
                   "which it may not do, so I stopped it. Ask again.")
SIGNED_OUT = "Antigravity is signed out. Sign in again in Connect your AI."
WRONG_MODE = ("Antigravity started in a mode where it acts without asking first and wouldn't switch back, so I didn't "
              "run it. Try again later.")
# agy names a call to an MCP server's tool "Run mcp_<server>_<tool>"; a proxied call is "MCP Tool <tool>", whose
# rawInput names the server. Every other title is one of agy's own tools.
MCP_TITLE = re.compile(rf"^(?:Run(?:ning)?\s+)?mcp_{MCP_SERVER_NAME}_(?P<tool>[A-Za-z0-9_]+)\??$")
PROXIED_TITLE = re.compile(r"^MCP Tool (?P<tool>[A-Za-z0-9_]+)\??$")
# The one ACP tool kind that isn't Athena's and doesn't stop the run: agy thinking, which touches nothing.
THINKING_KIND = "think"
GOOGLE_LINK = "https://accounts.google.com/"
LOGIN_PATHS = ("/o/oauth2/auth", "/o/oauth2/v2/auth")  # Google's sign-in page; agy versions differ in which they print
CODE_REDIRECT = "https://antigravity.google/oauth-callback"  # where `agy acp --login` sends Google; it shows a code


def profile_env(folder: Path) -> dict[str, str]:
    """What every agy process for a person gets on top of the clean environment: their own GEMINI_HOME, with the
    sign-in in a file there. agy 1.5 keeps a Google sign-in in one OS keyring entry for every profile unless it
    believes it runs over SSH, so SSH_CONNECTION is set (as T3 Code does); and it never updates itself mid-run."""
    return {"GEMINI_HOME": str(folder), "AGY_ACP_FORCE_FILE_STORAGE": "1",
            "SSH_CONNECTION": os.environ.get("SSH_CONNECTION") or "127.0.0.1 0 127.0.0.1 0",
            "AGY_CLI_DISABLE_AUTO_UPDATE": "true", "PYTHONUNBUFFERED": "1"}


def prepare_profile(folder: Path, *, checker: bool = False) -> None:
    """The person's folder as agy needs it: its settings say "this person's Google account", agy's own permission rules
    deny everything but Athena's tools (rewritten every time, so an edit there doesn't last), and nothing in it may run
    a command (no hooks.json) or start another MCP server (mcp_config.json lists none between runs)."""
    for sub in (folder / "config", folder / "antigravity-acp", folder / PERMISSIONS_FILE.parent):
        sub.mkdir(mode=0o700, parents=True, exist_ok=True)
    settings = folder / SETTINGS_FILE
    if not settings.exists():
        _write(settings, json.dumps({"auth": {"type": "oauth-personal"}}) + "\n")
    _write(folder / PERMISSIONS_FILE, json.dumps(CHECKER_PERMISSIONS if checker else PERMISSIONS, indent=2) + "\n")
    with contextlib.suppress(FileNotFoundError):
        (folder / HOOKS).unlink()
    _write(folder / MCP_CONFIG, json.dumps({"mcpServers": {}}) + "\n")


def signed_in(folder: Path) -> bool:
    return (folder / TOKEN_FILE).is_file()


def signed_in_since(folder: Path, started: float) -> bool:
    """agy wrote its sign-in file at or after `started` (time.time()): a sign-in from before doesn't count."""
    try:
        return (folder / TOKEN_FILE).stat().st_mtime >= started
    except OSError:
        return False


def _write(path: Path, text: str) -> None:
    """Replaced whole, mode 600 (it may name the run's token file)."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


@contextlib.asynccontextmanager
async def profile_lock(folder: Path, timeout: float) -> AsyncIterator[None]:
    """One run at a time in a person's folder, across Athena's processes (`athena serve` drafts, `athena acp` chats):
    agy reads that folder's mcp_config.json, which names the run's own bridge."""
    if fcntl is None:  # pragma: no cover
        yield
        return
    fd = os.open(folder / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise ProviderError("Your Antigravity is busy with another of your runs. Try again in a minute.") from None
                await asyncio.sleep(0.2)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


# ----- the Agent Client Protocol, as a client ---------------------------------------------------------------------------


class AcpError(Exception):
    """agy answered a request with an error."""

    def __init__(self, method: str, code: int, message: str):
        super().__init__(f"{method}: {message} ({code})")
        self.method, self.code, self.message = method, code, message

    @property
    def signed_out(self) -> bool:
        return self.code == SIGNED_OUT_CODE or (self.code == -32603 and NO_BROWSER in self.message.lower())


class AcpClient:
    """JSON-RPC 2.0 over agy's stdin and stdout, one message per line. agy's requests (a permission to act) go to
    `on_request`; its notifications (the turn's text, thoughts and tool calls) to `on_update`. An exception from
    either stops the run: the request agy is waiting for is refused first."""

    def __init__(self, proc: asyncio.subprocess.Process, on_update: Callable[[dict[str, Any]], Awaitable[None]],
                 on_request: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]):
        self.proc = proc
        self.on_update = on_update
        self.on_request = on_request
        self._next = 0
        self._waiting: dict[int, tuple[str, asyncio.Future[Any]]] = {}
        self.stderr: list[bytes] = []
        self.pump = asyncio.ensure_future(self._read())
        self._errs = asyncio.ensure_future(self._read_stderr())

    async def _send(self, message: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
        await self.proc.stdin.drain()

    async def request(self, method: str, params: dict[str, Any]) -> Any:
        self._next += 1
        rid = self._next
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._waiting[rid] = (method, future)
        await self._send({"id": rid, "method": method, "params": params})
        done, _ = await asyncio.wait([future, self.pump], return_when=asyncio.FIRST_COMPLETED)
        self._waiting.pop(rid, None)
        if future in done:
            return future.result()
        if (stopped := self.pump.exception()) is not None:
            raise stopped
        raise ProviderError(f"Antigravity stopped during {method}: {self.stderr_text()[-400:]}".strip())

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            await self._send({"method": method, "params": params})

    def stderr_text(self) -> str:
        return b"".join(self.stderr).decode(errors="replace")

    async def _read_stderr(self) -> None:
        assert self.proc.stderr is not None
        while chunk := await self.proc.stderr.read(65536):
            self.stderr.append(chunk)
            if len(self.stderr) > 64:
                del self.stderr[:32]

    async def _read(self) -> None:
        assert self.proc.stdout is not None
        while line := await self.proc.stdout.readline():
            try:
                msg = json.loads(line)
            except ValueError:
                continue  # agy's own log lines
            if not isinstance(msg, dict):
                continue
            if "method" in msg and "id" in msg:
                await self._answer(msg)
            elif "method" in msg:
                if msg["method"] == "session/update":
                    await self.on_update((msg.get("params") or {}).get("update") or {})
            elif "id" in msg:
                method, future = self._waiting.get(msg["id"]) or ("", None)
                if future is not None and not future.done():
                    if "error" in msg:
                        err = msg["error"] or {}
                        future.set_exception(AcpError(method, int(err.get("code") or 0), str(err.get("message") or "")))
                    else:
                        future.set_result(msg.get("result"))

    async def _answer(self, msg: dict[str, Any]) -> None:
        try:
            result = await self.on_request(msg["method"], msg.get("params") or {})
        except Refused as e:
            with contextlib.suppress(Exception):
                await self._send({"id": msg["id"], "result": e.answer})
            raise
        except AcpError as e:
            await self._send({"id": msg["id"], "error": {"code": e.code, "message": e.message}})
            return
        await self._send({"id": msg["id"], "result": result})

    async def close(self) -> None:
        """agy is stopped if it still runs and waited for, and both readers stop."""
        if self.proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self.proc.kill()
        for task in (self.pump, self._errs):
            if not task.done():
                task.cancel()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(asyncio.gather(self.pump, self._errs, self.proc.wait(), return_exceptions=True), 10)


class WrongMode(Exception):
    """The session is in a mode where agy acts without asking, and it can't be set back to `default`."""


class Refused(Exception):
    """agy asked to do something Athena doesn't allow: the request is refused (`answer`) and the run stops."""

    def __init__(self, answer: dict[str, Any], why: str):
        super().__init__(why)
        self.answer = answer


def _record(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def athena_tool(title: str, raw: Any) -> str | None:
    """The Athena tool a call is for, or None when it is one of agy's own tools or another server's."""
    raw = _record(raw)
    title = (title or "").strip()
    proxied = PROXIED_TITLE.match(title)
    if proxied:
        if raw.get("ServerName") == MCP_SERVER_NAME and raw.get("ToolName") == proxied["tool"]:
            return proxied["tool"]
        return None
    if isinstance(raw.get("CommandLine"), str):  # a shell command, whatever its title says
        return None
    match = MCP_TITLE.match(title)
    return match["tool"] if match else None


def _pick(options: list[Any], kinds: tuple[str, ...]) -> str | None:
    for kind in kinds:
        for option in options:
            if _record(option).get("kind") == kind and option.get("optionId"):
                return str(option["optionId"])
    return None


def permission_answer(params: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    """(allowed, the answer) for one `session/request_permission`: Athena's own tools once each, nothing else. Never
    "always allow": each call is asked about again. When agy offers no once-only choice, the call is refused."""
    call = _record(params.get("toolCall"))
    options = [o for o in params.get("options") or [] if isinstance(o, dict)]
    if athena_tool(str(call.get("title") or ""), call.get("rawInput")) is not None:
        option = _pick(options, ("allow_once",))
        if option is not None:
            return True, {"outcome": {"outcome": "selected", "optionId": option}}
    option = _pick(options, ("reject_once", "reject_always"))
    answer = {"outcome": {"outcome": "selected", "optionId": option}} if option else {"outcome": {"outcome": "cancelled"}}
    return False, answer


def _text_of(content: Any) -> str:
    """The text in an ACP content block, or a list of them (a tool call's content)."""
    if isinstance(content, list):
        return "\n".join(t for t in (_text_of(c) for c in content) if t)
    content = _record(content)
    if content.get("type") == "text":
        return str(content.get("text") or "")
    if content.get("type") == "content":
        return _text_of(content.get("content"))
    return ""


def _option_values(option: dict[str, Any]) -> list[str]:
    out = []
    for entry in option.get("options") or []:
        entry = _record(entry)
        if "value" in entry:
            out.append(str(entry["value"]))
        else:  # a group of options
            out += [str(_record(e).get("value")) for e in entry.get("options") or [] if "value" in _record(e)]
    return out


class Session:
    """One `agy acp` process with one session, for a run or a Test."""

    def __init__(self, exe: str, env: dict[str, str], cwd: Path, *, on_update: Callable[[dict[str, Any]], Awaitable[None]],
                 on_request: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]):
        self.exe, self.env, self.cwd = exe, env, cwd
        self.on_update, self.on_request = on_update, on_request
        self.client: AcpClient | None = None
        self.session_id = ""
        self.spawned_at = 0.0
        self.setup: dict[str, Any] = {}

    async def start(self) -> None:
        self.spawned_at = time.time()
        proc = await asyncio.create_subprocess_exec(self.exe, "acp", cwd=str(self.cwd), env=self.env,
                                                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE, limit=64 * 1024 * 1024)
        self.client = AcpClient(proc, self.on_update, self.on_request)
        await self.client.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
            "clientInfo": {"name": "athena", "title": "Athena"}})
        # MCP servers come from the person's mcp_config.json (written for this run), not from here.
        self.setup = _record(await self.client.request("session/new", {"cwd": str(self.cwd), "mcpServers": []}))
        self.session_id = str(self.setup.get("sessionId") or "")
        # `default` is the mode where agy asks before acting. Any other mode (a person's `auto`, say) is set back, and
        # a session that can't be is not run.
        modes = _record(self.setup.get("modes"))
        current = modes.get("currentModeId")
        if modes and current != "default":
            if not any(_record(m).get("id") == "default" for m in modes.get("availableModes") or []):
                raise WrongMode(f"mode {current!r}, and no default mode is offered")
            try:
                await self.client.request("session/set_mode", {"sessionId": self.session_id, "modeId": "default"})
            except AcpError as e:
                raise WrongMode(f"mode {current!r}, and setting default failed: {e}") from None

    async def choose(self, model: str | None, effort: str | None) -> None:
        """The model and the thinking level, when set and when agy offers them for this account."""
        assert self.client is not None
        options = [_record(o) for o in self.setup.get("configOptions") or []]
        model_option = next((o for o in options if o.get("id") == "model"), None)
        if model:
            listed = _option_values(model_option) if model_option else []
            offered = [str(_record(m).get("modelId")) for m in _record(self.setup.get("models")).get("availableModels") or []]
            if model_option is not None and model in listed:
                await self.client.request("session/set_config_option",
                                          {"sessionId": self.session_id, "configId": "model", "value": model})
            elif model in offered:
                await self.client.request("session/set_model", {"sessionId": self.session_id, "modelId": model})
            elif listed or offered:
                raise ProviderError(f"Antigravity model '{model}' isn't available for this Google account. "
                                    f"It offers: {', '.join(listed or offered)}.")
        thinking = next((o for o in options if o.get("category") == "thought_level"), None)
        if effort and thinking is not None and effort in _option_values(thinking):
            await self.client.request("session/set_config_option",
                                      {"sessionId": self.session_id, "configId": thinking.get("id"), "value": effort})

    async def wait_for_mcp(self, folder: Path, names: list[str]) -> None:
        """agy lists an MCP server's tools a moment after the session starts: wait for that, up to a few seconds."""
        deadline = time.monotonic() + MCP_WAIT_SECONDS
        while time.monotonic() < deadline:
            try:
                if all((folder / LOADED_DIR / n).stat().st_mtime >= self.spawned_at - 1 for n in names):
                    return
            except OSError:
                pass
            await asyncio.sleep(0.1)
        log.info("agy hadn't listed the tools of %s after %.0fs; prompting anyway", ", ".join(names), MCP_WAIT_SECONDS)

    async def prompt(self, text: str) -> dict[str, Any]:
        assert self.client is not None
        return _record(await self.client.request("session/prompt", {"sessionId": self.session_id,
                                                                     "prompt": [{"type": "text", "text": text}]}))

    async def cancel(self) -> None:
        if self.client is not None and self.session_id:
            await self.client.notify("session/cancel", {"sessionId": self.session_id})

    async def close(self) -> None:
        if self.client is not None:
            await self.client.close()


async def _refuse_everything(method: str, params: dict[str, Any]) -> dict[str, Any]:
    if method == "session/request_permission":
        _, answer = permission_answer({**params, "toolCall": {}})
        raise Refused(answer, f"asked to act during a Test: {_record(params.get('toolCall')).get('title')}")
    raise AcpError(method, -32601, "not offered by Athena")


async def _ignore(update: dict[str, Any]) -> None:
    return None


async def check_sign_in(exe: str, env: dict[str, str], folder: Path, cwd: Path, timeout: float) -> tuple[bool, str]:
    """A tiny turn with the person's own sign-in and no tools of Athena's: (worked, what went wrong in agy's words)."""
    words: list[str] = []

    async def collect(update: dict[str, Any]) -> None:
        if update.get("sessionUpdate") == "agent_message_chunk":
            words.append(_text_of(update.get("content")))

    async with profile_lock(folder, timeout):
        prepare_profile(folder)
        session = Session(exe, env, cwd, on_update=collect, on_request=_refuse_everything)
        try:
            await asyncio.wait_for(_test_turn(session), timeout)
        except TimeoutError:
            return False, f"Antigravity didn't answer within {timeout:.0f} seconds. Try again."
        except AcpError as e:
            return False, SIGNED_OUT if e.signed_out else str(e)
        except WrongMode as e:
            log.warning("antigravity Test refused: %s", e)
            return False, WRONG_MODE
        except (ProviderError, Refused, OSError) as e:
            return False, str(e)
        finally:
            await session.close()
    return (True, "") if "".join(words).strip() else (False, "Antigravity answered with nothing.")


async def _test_turn(session: Session) -> None:
    await session.start()
    await session.prompt(TEST_PROMPT)


# ----- the provider ------------------------------------------------------------------------------------------------------


class AntigravityProvider(CliProvider):
    """`agy acp` with only Athena's MCP server and a refusal for everything else. A person's own AI only."""

    name = "antigravity"
    binary = "agy"
    login_hint = "Connect your AI → Antigravity → Sign in with Google"
    cli_env: ClassVar[dict[str, str]] = {}

    def refused(self, why: str) -> Exception:
        """agy tried one of its own tools: the run stops, with one line for the person (not a problem with their
        sign-in)."""
        from ..ai_connections import PersonalAIError

        log.warning("antigravity tried to act outside Athena's tools: %s", why[:200])
        return PersonalAIError(COMMAND_REFUSED)

    async def run(self, req: RunRequest, result: RunResult) -> None:
        if not self.personal:
            raise BrainUnavailable("Antigravity runs only as a person's own AI (Connect your AI)")
        self.check()
        self.own_run(req)
        folder = Path(str((req.env or {}).get("GEMINI_HOME") or ""))
        if not folder.is_absolute() or not folder.is_dir():
            raise BrainUnavailable(SIGNED_OUT)
        timeout = self.config.model.timeout_seconds
        names: dict[str, str] = {}
        message: list[str] = []
        stopped: list[Exception] = []

        async def on_update(update: dict[str, Any]) -> None:
            kind = update.get("sessionUpdate")
            if kind == "agent_message_chunk":
                text = _text_of(update.get("content"))
                if text:
                    message.append(text)
                    await req.listener.text(text)
            elif kind == "agent_thought_chunk":
                text = _text_of(update.get("content"))
                if text:
                    await req.listener.thought(text)
            elif kind == "tool_call":
                cid = str(update.get("toolCallId") or "")
                tool = athena_tool(str(update.get("title") or ""), update.get("rawInput"))
                thinking = update.get("kind") == THINKING_KIND and "CommandLine" not in _record(update.get("rawInput"))
                if self.checker:  # no tools at all, Athena's included
                    if thinking:
                        return
                    raise CheckerUsedTool(str(update.get("title") or update.get("kind") or "a tool"))
                if tool is None:
                    # agy reads and writes files in its working folder without asking, so anything but Athena's tools
                    # and agy thinking stops the run, whether or not it asked first.
                    if thinking:
                        return
                    raise self.refused(f"{update.get('title') or '(no title)'} (kind {update.get('kind') or 'none'})")
                names[cid] = tool
                message.clear()  # the answer is what it says after its last tool call
                result.tool_calls += 1
                raw = _record(update.get("rawInput"))
                args = _record(raw.get("Arguments")) if "ToolName" in raw else raw
                await req.listener.tool_start(cid, self.lookup(tool, req.extra_tools), tool, args)
            elif kind == "tool_call_update":
                cid = str(update.get("toolCallId") or "")
                status = update.get("status")
                if cid in names and status in ("completed", "failed"):
                    text = _text_of(update.get("content")) or json.dumps(update.get("rawOutput") or "", default=str)
                    if "Queued as draft drf_" in text:
                        result.queued_drafts.append(text.split("Queued as draft ")[1].split(";")[0].strip())
                    await req.listener.tool_end(cid, names.pop(cid), text[:6000], status == "failed")

        async def on_request(method: str, params: dict[str, Any]) -> dict[str, Any]:
            if method == "session/request_permission":
                if self.checker:  # no tools at all: every request is refused and the check stops
                    _, answer = permission_answer({**params, "toolCall": {}})
                    call = _record(params.get("toolCall"))
                    stopped.append(CheckerUsedTool(str(call.get("title") or call.get("kind") or "a tool")))
                    raise Refused(answer, str(stopped[-1]))
                ok, answer = permission_answer(params)
                if not ok:
                    call = _record(params.get("toolCall"))
                    error = self.refused(str(call.get("title") or call.get("kind") or "a tool"))
                    stopped.append(error)
                    raise Refused(answer, str(error))
                return answer
            raise AcpError(method, -32601, "not offered by Athena")  # files and terminals: Athena offers neither

        async with self.folders(req, AGY_FOLDER) as (work, _, launch), profile_lock(folder, timeout):
            prepare_profile(folder, checker=launch is None)
            if launch is not None:  # the claim checker gets no MCP server: mcp_config.json stays empty
                command, args, env = launch
                _write(folder / MCP_CONFIG, json.dumps({"mcpServers": {MCP_SERVER_NAME: {"command": command, "args": args,
                                                                                        "env": env}}}) + "\n")
            session = Session(self.executable() or self.binary, {**self.run_environment(req), **self.cli_env}, work,
                              on_update=on_update, on_request=on_request)
            rule = ("You have no tools. Answer only from the text below." if launch is None
                    else f"Use only the `{MCP_SERVER_NAME}` MCP tools to act.")
            prompt = (f"<athena_operating_instructions>\n{self.system_prompt}\n</athena_operating_instructions>\n\n"
                      f"{rule}\n\n" + self.prompt(req))
            try:
                end = await self._turn(session, folder, prompt, req, timeout)
            except Refused:
                raise (stopped[0] if stopped else self.refused("a tool")) from None
            except WrongMode as e:
                from ..ai_connections import PersonalAIError

                log.warning("antigravity run refused: %s", e)
                raise PersonalAIError(WRONG_MODE) from None
            except AcpError as e:
                if e.signed_out:
                    raise BrainUnavailable(SIGNED_OUT) from None
                self.fail(1, session.client.stderr_text() if session.client else "", str(e))
                return
            finally:
                await session.close()
                with contextlib.suppress(OSError):
                    _write(folder / MCP_CONFIG, json.dumps({"mcpServers": {}}) + "\n")
        if end is None:
            result.stop_reason = "cancelled"
            return
        usage = _record(end.get("usage"))
        result.input_tokens += int(usage.get("inputTokens") or usage.get("input_tokens") or 0)
        result.output_tokens += int(usage.get("outputTokens") or usage.get("output_tokens") or 0)
        result.text = "".join(message).strip()
        reason = end.get("stopReason")
        if reason == "refusal":
            result.stop_reason = "refusal"
        elif reason == "max_tokens":
            result.stop_reason = "max_tokens"
        elif reason == "max_turn_requests":
            result.stop_reason = "max_turn_requests"
        else:
            result.stop_reason = "end_turn"
        self.remember(result, req)

    async def _turn(self, session: Session, folder: Path, prompt: str, req: RunRequest, timeout: float) -> dict[str, Any] | None:
        """Start, choose the model, prompt once. None when the person cancelled the run."""

        async def go() -> dict[str, Any]:
            await session.start()
            # A run takes no thinking level: a person's own AI is built from the team's model settings
            # (Brain._personal), whose effort is for the team's model. Only the claim checker sets one (`effort`: the
            # person's check_effort, else verification.effort).
            await session.choose(self.config.model.name, self.effort if self.checker else None)
            if not self.checker:
                await session.wait_for_mcp(folder, [MCP_SERVER_NAME])
            return await session.prompt(prompt)

        turn = asyncio.ensure_future(go())
        waiters: list[asyncio.Future[Any]] = [turn] + ([asyncio.ensure_future(req.cancel.wait())] if req.cancel else [])
        try:
            done, _ = await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if turn in done:
                return turn.result()
            await session.cancel()
            if req.cancel is not None and req.cancel.is_set():
                return None
            raise ProviderError(f"{self.name} timed out after {timeout:.0f}s")
        finally:
            for w in waiters:
                if not w.done():
                    w.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.gather(*waiters, return_exceptions=True)


def parse_login_link(line: str) -> str | None:
    """The Google sign-in link `agy acp --login` prints, when it is one: Google's page, asking for a code, coming back
    to Antigravity's page that shows the code. Anything else is not shown to a person."""
    line = line.strip()
    if not line.startswith(GOOGLE_LINK) or len(line) > 16384 or any(c.isspace() for c in line):
        return None
    url = urlsplit(line)
    query = parse_qs(url.query)
    if url.netloc != "accounts.google.com" or url.path not in LOGIN_PATHS or url.username or url.password or url.fragment:
        return None
    if query.get("response_type") != ["code"] or len(query.get("state") or []) != 1 or query.get("redirect_uri") != [CODE_REDIRECT]:
        return None
    return line


def login_answer(link: str, pasted: str) -> str | None:
    """What a person pasted back, when it answers this sign-in: the code Antigravity's page shows, or that page's whole
    address with this sign-in's state. None for anything else (a line break would be a second answer)."""
    value = (pasted or "").strip()
    if re.fullmatch(r"[\w./~-]{1,2048}", value):
        return value
    if len(value) > 16384 or any(c.isspace() for c in value):
        return None
    url = urlsplit(value)
    query = parse_qs(url.query)
    state = parse_qs(urlsplit(link).query).get("state")
    if f"{url.scheme}://{url.netloc}{url.path}" != CODE_REDIRECT or url.username or url.password:
        return None
    if query.get("state") != state or len(query.get("code") or []) != 1 or not query["code"][0]:
        return None
    return value
