"""Subscription-friendly providers: drive the official Claude Code or Codex CLI in headless mode (and, as a person's
own AI only, Antigravity over ACP: providers/antigravity.py).

Two ways to run them:
- a person's own AI (`personal`, the usual way): each person connects their own Claude or ChatGPT plan
  (ai_connections.py) and a run for them gets their sign-in only, through RunRequest.env, with the server's own
  sign-in variables removed. It runs only that person's work: their chats, a draft they start, and background drafts
  for tickets they own (Background mode "Each owner's own AI", while their switch is on).
- the team's model (`model.provider: claude-code | codex`): the CLI the server itself is signed in to.

Either way the CLI gets Athena's tools over MCP (`athena mcp-serve`) and nothing else. That helper is a proxy to the
run's bridge (run_bridge.py): every tool call runs here, in the process that runs the chat, through Athena's autonomy
gate, as the chat's person and with its `permission` callback. So L3+ actions become drafts for human approval, and
a change the person must confirm shows its card in the chat app, as with any other model.

The claim checker (`checker`, verification.py) is the one exception: it gets no tools at all. Athena's MCP server isn't
attached, no other MCP server is loaded, the built-in tools stay off, and a run that calls a tool anyway is stopped
(CheckerUsedTool). Its model and effort (`effort`) go on the command line.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from .. import run_bridge
from .base import BrainUnavailable, Provider, ProviderError, RunRequest, RunResult

if TYPE_CHECKING:
    from ..config import Config

log = logging.getLogger("athena.providers.cli")

MCP_SERVER_NAME = "athena"
AUTH_HINTS = ("not logged in", "please log in", "/login", "invalid api key", "authentication", "unauthorized", "codex login")
# How long one Athena tool call may take before the CLI gives up on it: long enough for a person to read a confirmation
# card and press Allow. Claude Code reads MCP_TOOL_TIMEOUT (milliseconds), Codex mcp_servers.<name>.tool_timeout_sec.
TOOL_TIMEOUT_SECONDS = 900
# The folders a run makes in the temp directory (run_folders): the CLI's working directory and the private one.
CLAUDE_FOLDER, CODEX_FOLDER, PRIVATE_FOLDER = "athena-claude-", "athena-codex-", "athena-cfg-"
AGY_FOLDER = "athena-agy-"  # a person's own Antigravity (providers/antigravity.py)
# A run folder this old belongs to no run that is still going (or twice the longest run's time limit, if that is more).
STALE_FOLDER_SECONDS = 3600.0


class CheckerUsedTool(ProviderError):
    """The claim checker called a tool, which it may not do: the run stops and the draft is "not verified"."""

    def __init__(self, name: str):
        super().__init__(f"the claim checker tried to use a tool ({name[:80]})")


def _write_private(path: Path, text: str) -> None:
    """Created with mode 600 from the start, so it is never readable by anyone else, not even for a moment."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def clear_stale_run_folders(config: Config, *, at: float | None = None) -> int:
    """Remove the run folders earlier processes left in the temp directory, and say how many. A run removes its own
    folders when it ends; these are from a process that was killed mid-run, or whose cleanup failed (issue 50 left
    about 24,000). Called when `athena serve` and `athena acp` start.

    Only Athena's own: a real directory with one of the run-folder names, owned by this user, directly in the temp
    directory. Only stale ones: other Athena processes share the directory (each chat's `athena acp`), so a folder
    younger than any run could be is left for its run to remove."""
    longest = max([config.model.timeout_seconds, *(m.timeout_seconds or 0 for m in config.models)])
    cutoff = (time.time() if at is None else at) - max(STALE_FOLDER_SECONDS, 2 * longest)
    me = os.geteuid() if hasattr(os, "geteuid") else None
    removed = 0
    try:
        with os.scandir(tempfile.gettempdir()) as found:
            entries = [e for e in found if e.name.startswith((CLAUDE_FOLDER, CODEX_FOLDER, PRIVATE_FOLDER, AGY_FOLDER))]
    except OSError as e:
        log.warning("could not look for stale run folders: %s", e)
        return 0
    for entry in entries:
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:  # gone already: its run, or another process starting, removed it
            continue
        if not stat.S_ISDIR(info.st_mode) or info.st_mtime > cutoff or (me is not None and info.st_uid != me):
            continue
        shutil.rmtree(entry.path, ignore_errors=True)  # never follows a link out of the folder
        removed += not os.path.lexists(entry.path)
    if removed:
        log.info("removed %d stale run folder(s) from %s", removed, tempfile.gettempdir())
    return removed


class CliProvider(Provider):
    binary: ClassVar[str] = ""
    # Tool calls run in this process through the run bridge, with the chat's permission callback: cards work.
    supports_permission = True
    cli_env: ClassVar[dict[str, str]] = {}  # set in the CLI's own environment, on top of run_environment
    personal: bool = False  # a person's own AI: runs only with their RunRequest.env, and a failure is theirs alone
    locate: Any = None  # for a person's own AI: finds the CLI each time (ai_connections.binary)
    checker: bool = False  # the claim checker (verification.py): no tools and no MCP server at all
    effort: str | None = None  # passed to the CLI when set; only the claim checker sets it

    def check(self) -> None:
        if self.personal:
            if not self.executable():
                raise BrainUnavailable(f"`{self.binary}` isn't installed on the Athena server; ask an Admin to install it")
            return
        if self._unavailable:
            raise BrainUnavailable(self._unavailable)
        if not self.executable():
            raise BrainUnavailable(f"`{self.config.model.cli_path or self.binary}` not found; install it or set model.cli_path")

    def executable(self) -> str | None:
        if self.locate is not None:
            return self.locate()
        return shutil.which(self.config.model.cli_path or self.binary)

    def mcp_launch(self, secrets_dir: Path, host: str, port: int, token: str) -> tuple[str, list[str], dict[str, str]]:
        """How the CLI should start Athena's MCP helper for this run: a proxy to the run's bridge.

        It gets the bridge's address and a file with the run's token (0600, in a private 0700 directory that is not
        the CLI's working directory), and nothing else: no configuration, no key, not even whose run it is. Who the
        person is, their tools and their cards stay in this process. The token works only until the run ends, and
        the directory goes with it; a CLI may start the helper more than once in a run.
        """
        token_file = secrets_dir / "run-token"
        _write_private(token_file, token)
        env = {run_bridge.BRIDGE_ENV: f"{host}:{port}", run_bridge.TOKEN_FILE_ENV: str(token_file)}
        return sys.executable, ["-m", "athena", "mcp-serve"], env

    @contextlib.asynccontextmanager
    async def run_folders(self, req: RunRequest, prefix: str) -> AsyncIterator[tuple[Path, Path, tuple[str, list[str], dict[str, str]]]]:
        """For one run: the CLI's empty working directory, a private directory, and how to start the helper, with the
        run open on the bridge (its person, its tools, its permission callback) until the run ends."""
        with tempfile.TemporaryDirectory(prefix=prefix) as tmp, tempfile.TemporaryDirectory(prefix=PRIVATE_FOLDER) as secret:
            bridge = run_bridge.bridge()
            host, port, token = await bridge.open(self.toolbox, req.ctx, req.extra_tools, req.permission)
            try:
                yield Path(tmp), Path(secret), self.mcp_launch(Path(secret), host, port, token)
            finally:
                await bridge.close(token)

    @contextlib.asynccontextmanager
    async def folders(self, req: RunRequest, prefix: str) -> AsyncIterator[tuple[Path, Path, tuple[str, list[str], dict[str, str]] | None]]:
        """run_folders, or for the claim checker the two folders alone: it has no tools, so no bridge and no helper."""
        if not self.checker:
            async with self.run_folders(req, prefix) as found:
                yield found
            return
        with tempfile.TemporaryDirectory(prefix=prefix) as tmp, tempfile.TemporaryDirectory(prefix=PRIVATE_FOLDER) as secret:
            yield Path(tmp), Path(secret), None

    def prompt(self, req: RunRequest) -> str:
        """CLI sessions don't persist; an ACP conversation is replayed as a transcript."""
        if not req.history:
            return req.task
        turns = "\n\n".join(f"{t['role'].upper()}: {t['text']}" for t in req.history)
        return f"<conversation_so_far>\n{turns}\n</conversation_so_far>\n\n{req.task}"

    def remember(self, result: RunResult, req: RunRequest) -> None:
        result.messages[:] = [*req.history, {"role": "user", "text": req.task}, {"role": "assistant", "text": result.text}]

    @staticmethod
    def short(name: str) -> str:
        prefix = f"mcp__{MCP_SERVER_NAME}__"
        return name[len(prefix):] if name.startswith(prefix) else name

    def describe(self) -> str:
        return f"{self.name} · your account" if self.personal else super().describe()

    def own_run(self, req: RunRequest) -> None:
        """A person's own AI runs only with that person's own sign-in, never the server's. Who may pass one: their chats,
        a draft they start, and, in Background mode "Each owner's own AI", background drafts for tickets they own."""
        if self.personal and req.env is None:
            raise BrainUnavailable("a person's own AI runs only with that person's own sign-in")

    @staticmethod
    def note_init(ev: dict[str, Any], req: RunRequest) -> None:
        """Log what the CLI says it offers the model when the run starts: how many of Athena's tools arrived, and how
        many of those come from connected MCP servers. If a server's tools never get used, this says whether they
        reached the model at all (issue #59)."""
        tools = [t for t in ev.get("tools") or [] if isinstance(t, str)]
        ours = [t for t in tools if t.startswith(f"mcp__{MCP_SERVER_NAME}__")]
        servers = {s.get("name"): s.get("status") for s in ev.get("mcp_servers") or [] if isinstance(s, dict)}
        log.info("claude-code run (%s, case %s): %d tools offered, %d of Athena's, %d from MCP servers; athena MCP %s",
                 req.ctx.origin, req.ctx.case_id or "-", len(tools), len(ours),
                 sum(1 for t in ours if t.startswith(f"mcp__{MCP_SERVER_NAME}__mcp__")), servers.get(MCP_SERVER_NAME, "not listed"))

    @staticmethod
    def run_environment(req: RunRequest) -> dict[str, str]:
        """A person's run: a few plain variables of the server's, their own folder as HOME and their own sign-in, and
        nothing else (ai_connections.apply_env). The team's model: the same plain variables plus the server's own AI
        sign-ins (ai_connections.SCRUB) and Bedrock or Vertex settings, never its other keys (ATHENA_SECRET_KEY, the
        database URL, connector tokens)."""
        from ..ai_connections import SCRUB_ALL, apply_env, clean_env, team_cloud_env

        if req.env is None:
            return {**clean_env(""), **team_cloud_env(), **{k: os.environ[k] for k in SCRUB_ALL if k in os.environ}, "NO_COLOR": "1"}

        return apply_env(req.env)

    async def spawn(self, args: list[str], stdin_text: str, cwd: Path, req: RunRequest, on_line: Any) -> tuple[int, str]:
        env = {**self.run_environment(req), **self.cli_env}
        proc = await asyncio.create_subprocess_exec(*args, cwd=str(cwd), env=env, stdin=asyncio.subprocess.PIPE,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                    limit=64 * 1024 * 1024)
        assert proc.stdin and proc.stdout and proc.stderr
        stderr_chunks: list[bytes] = []
        waiters: list[asyncio.Future[Any]] = []
        # From here every way out (a failure, a timeout, the run being cancelled) stops the CLI and waits for it, so its
        # pipes close and it isn't left running in a folder that is about to be removed.
        try:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):  # it quit before reading: stderr says why
                proc.stdin.write(stdin_text.encode())
                await proc.stdin.drain()
            proc.stdin.close()

            async def read_stderr() -> None:
                while chunk := await proc.stderr.read(65536):  # type: ignore[union-attr]
                    stderr_chunks.append(chunk)

            async def read_stdout() -> None:
                while line := await proc.stdout.readline():  # type: ignore[union-attr]
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    await on_line(event)

            pump = asyncio.gather(read_stdout(), read_stderr(), proc.wait())
            waiters = [pump] + ([asyncio.ensure_future(req.cancel.wait())] if req.cancel else [])
            done, _ = await asyncio.wait(waiters, timeout=self.config.model.timeout_seconds, return_when=asyncio.FIRST_COMPLETED)
            if pump not in done:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), 10)
                if req.cancel is not None and req.cancel.is_set():
                    return -1, "cancelled"
                raise ProviderError(f"{self.name} timed out after {self.config.model.timeout_seconds:.0f}s")
        finally:
            await self._stop(proc, waiters)
        if (stopped := pump.exception()) is not None:  # an event handler stopped the run (a refused command)
            raise stopped
        return proc.returncode or 0, b"".join(stderr_chunks).decode(errors="replace")

    @staticmethod
    async def _stop(proc: asyncio.subprocess.Process, waiters: list[asyncio.Future[Any]]) -> None:
        """The CLI is killed if it still runs and waited for, and every reader stops, so nothing it had open stays open."""
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        for w in waiters:
            if not w.done():
                w.cancel()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(asyncio.gather(*waiters, proc.wait(), return_exceptions=True), 10)

    def fail(self, code: int, stderr: str, detail: str = "") -> None:
        text = f"{detail} {stderr}".lower()
        if self.personal:  # the person's own sign-in: theirs to fix, and nobody else's model stops
            raise BrainUnavailable((detail or stderr).strip()[-600:] or f"{self.binary} exited {code}")
        if any(h in text for h in AUTH_HINTS):
            self.mark_unavailable(f"{self.binary} is not signed in ({stderr.strip()[-200:]})")
            raise BrainUnavailable(f"`{self.binary}` is not signed in. Run `{self.login_hint}`.")
        raise ProviderError(f"{self.binary} exited {code}: {(detail or stderr).strip()[-800:]}")

    login_hint: ClassVar[str] = ""


class ClaudeCodeProvider(CliProvider):
    """`claude -p` with every built-in tool disabled and only Athena's MCP server attached."""

    name = "claude-code"
    binary = "claude"
    login_hint = "claude auth login"
    cli_env: ClassVar[dict[str, str]] = {"MCP_TOOL_TIMEOUT": str(TOOL_TIMEOUT_SECONDS * 1000)}
    LOGIN_ENV: ClassVar[tuple[str, ...]] = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")

    def check(self) -> None:
        super().check()
        if self.personal:
            return
        # On Linux (servers, containers) a sign-in is an env token or ~/.claude/.credentials.json. macOS keeps it
        # in the Keychain, which there's no cheap way to read, so there we find out on the first run.
        if sys.platform != "darwin" and not self._signed_in():
            raise BrainUnavailable("Claude Code is not signed in: set CLAUDE_CODE_OAUTH_TOKEN (run `claude setup-token` "
                                   f"on any machine where you're signed in) or run `{self.login_hint}`")

    def _signed_in(self) -> bool:
        if any(os.environ.get(k) for k in self.LOGIN_ENV):
            return True
        home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        return (home / ".credentials.json").is_file()

    async def run(self, req: RunRequest, result: RunResult) -> None:
        self.check()
        self.own_run(req)
        async with self.folders(req, CLAUDE_FOLDER) as (work, _, launch):
            if launch is None:  # the claim checker: --strict-mcp-config with no --mcp-config loads no MCP server at all
                mcp = ["--strict-mcp-config"]
            else:
                command, args, env = launch
                mcp_config = {"mcpServers": {MCP_SERVER_NAME: {"type": "stdio", "command": command, "args": args, "env": env}}}
                mcp = ["--strict-mcp-config", "--mcp-config", json.dumps(mcp_config), "--allowedTools", f"mcp__{MCP_SERVER_NAME}"]
            argv = [
                self.executable() or self.binary, "-p",
                "--output-format", "stream-json", "--verbose",
                "--tools", "",                                  # no Bash/Read/Edit/Web: Athena's tools only
                *mcp,
                "--permission-mode", "dontAsk",
                "--system-prompt", self.system_prompt,
                "--setting-sources", "local",                   # ignore user/project settings and hooks
                "--no-session-persistence",
            ]
            if self.config.model.name:
                argv += ["--model", self.config.model.name]
            if self.effort:
                argv += ["--effort", self.effort]
            names: dict[str, str] = {}
            final: dict[str, Any] = {}

            async def on_event(ev: dict[str, Any]) -> None:
                kind = ev.get("type")
                content = (ev.get("message") or {}).get("content") or []
                if kind == "assistant":
                    for block in content if isinstance(content, list) else []:
                        if block.get("type") == "text" and block.get("text"):
                            result.text = block["text"]
                            await req.listener.text(block["text"])
                        elif block.get("type") == "thinking" and block.get("thinking"):
                            await req.listener.thought(block["thinking"])
                        elif block.get("type") == "tool_use":
                            if self.checker:
                                result.tool_calls += 1
                                raise CheckerUsedTool(str(block.get("name", "")))
                            name = self.short(block.get("name", ""))
                            names[block.get("id", "")] = name
                            result.tool_calls += 1
                            await req.listener.tool_start(block.get("id", ""), self.lookup(name, req.extra_tools), name,
                                                          block.get("input") or {})
                elif kind == "user":
                    for block in content if isinstance(content, list) else []:
                        if block.get("type") == "tool_result":
                            out = block.get("content")
                            if isinstance(out, list):
                                out = "\n".join(p.get("text", "") for p in out if isinstance(p, dict))
                            text = str(out or "")
                            if "Queued as draft drf_" in text:
                                result.queued_drafts.append(text.split("Queued as draft ")[1].split(";")[0].strip())
                            tid = block.get("tool_use_id", "")
                            await req.listener.tool_end(tid, names.get(tid, ""), text, bool(block.get("is_error")))
                elif kind == "result":
                    final.update(ev)
                elif kind == "system" and ev.get("subtype") == "init":
                    self.note_init(ev, req)

            code, stderr = await self.spawn(argv, self.prompt(req), work, req, on_event)
        if code == -1:
            result.stop_reason = "cancelled"
            return
        usage = final.get("usage") or {}
        result.input_tokens += sum(int(usage.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        result.output_tokens += int(usage.get("output_tokens") or 0)
        if final.get("result"):
            result.text = final["result"]
        if not final or final.get("is_error"):
            self.fail(code, stderr, str(final.get("result") or final.get("subtype") or ""))
        result.stop_reason = "max_turn_requests" if final.get("subtype") == "error_max_turns" else "end_turn"
        self.remember(result, req)


def _toml(value: Any) -> str:
    """Values for `codex -c key=value` (TOML). JSON strings and arrays are valid TOML."""
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k} = {json.dumps(v)}" for k, v in value.items()) + "}"
    return json.dumps(value)


# Codex's command tools off (docs/build/CODEX-SANDBOX.md): its read-only sandbox still lets a command read any file the
# server can, so the model gets no command tool at all. view_image would read an image from any path. MCP tools stay.
NO_COMMANDS = ("--disable", "shell_tool", "--disable", "unified_exec", "--disable", "view_image")
# The claim checker also gets none of Codex's other tools that are on by default (names from `codex features list`,
# 0.166). Web search is off unless asked for (`--search`). Any other item than its answer still stops the run.
CHECKER_OFF = ("--disable", "apps", "--disable", "plugins", "--disable", "multi_agent", "--disable", "image_generation",
               "--disable", "browser_use", "--disable", "computer_use")
CHECKER_ITEMS = ("agent_message", "reasoning", "error")
COMMAND_REFUSED = "Codex tried to run a command on the Athena server, which it may not do, so I stopped it. Ask again."


class CodexProvider(CliProvider):
    """`codex exec` with no command tools, in a read-only sandbox in an empty directory, with Athena's MCP server added."""

    name = "codex"
    binary = "codex"
    login_hint = "codex login"

    def command_refused(self) -> Exception:
        """A command event despite NO_COMMANDS: the run stops. For a person, one line in their chat (not a problem with
        their sign-in); for the team's model, a failed run."""
        if self.personal:
            from ..ai_connections import PersonalAIError

            return PersonalAIError(COMMAND_REFUSED)
        return ProviderError(COMMAND_REFUSED)

    async def run(self, req: RunRequest, result: RunResult) -> None:
        self.check()
        self.own_run(req)
        async with self.folders(req, CODEX_FOLDER) as (work, secret, launch):  # work: Codex's sandbox root, stays empty
            last = secret / "last-message.txt"
            argv = [
                self.executable() or self.binary, "exec", "--json",
                "--skip-git-repo-check", "--ephemeral", "--ignore-user-config",
                "--sandbox", "read-only", "-C", str(work), "-o", str(last),
                *NO_COMMANDS,
                "-c", 'approval_policy="never"',
                "-c", 'shell_environment_policy.inherit="none"',
            ]
            if launch is None:  # the claim checker: no MCP server (--ignore-user-config loads none) and no other tool
                argv += CHECKER_OFF
            else:
                command, args, env = launch
                argv += [
                    "-c", f"mcp_servers.{MCP_SERVER_NAME}.command={_toml(command)}",
                    "-c", f"mcp_servers.{MCP_SERVER_NAME}.args={_toml(args)}",
                    "-c", f"mcp_servers.{MCP_SERVER_NAME}.env={_toml(env)}",
                    # Wait for Athena's helper before the first turn (else that turn may have no Athena tools; plan 016's
                    # finding in docs/build/CODEX-SANDBOX.md), and give a call time for the person to answer its card.
                    "-c", f"mcp_servers.{MCP_SERVER_NAME}.required=true",
                    "-c", f"mcp_servers.{MCP_SERVER_NAME}.tool_timeout_sec={TOOL_TIMEOUT_SECONDS}",
                    # Codex asks before every MCP call; Athena's own gate decides instead (L3+ become drafts).
                    "-c", f'mcp_servers.{MCP_SERVER_NAME}.default_tools_approval_mode="approve"',
                ]
            if self.config.model.name:
                argv += ["-m", self.config.model.name]
            if self.effort:
                argv += ["-c", f"model_reasoning_effort={_toml(self.effort)}"]
            argv.append("-")  # prompt on stdin
            act = "" if launch is None else "Use only the `athena` MCP tools to act.\n\n"
            prompt = (f"<athena_operating_instructions>\n{self.system_prompt}\n</athena_operating_instructions>\n\n"
                      + act + self.prompt(req))
            errors: list[str] = []

            async def on_event(ev: dict[str, Any]) -> None:
                kind = ev.get("type", "")
                item = ev.get("item") or {}
                itype = item.get("type") or item.get("item_type") or ""
                if self.checker and itype and itype not in CHECKER_ITEMS:  # anything but its answer is a tool: it stops here
                    result.tool_calls += 1
                    raise CheckerUsedTool(str(item.get("tool") or itype))
                if itype == "command_execution":  # turned off (NO_COMMANDS): if one shows up anyway, the run ends here
                    log.warning("codex tried to run a command (run %s): %s", req.ctx.run_id, str(item.get("command", ""))[:200])
                    raise self.command_refused()
                if kind == "item.started" and itype == "mcp_tool_call":
                    name = item.get("tool", "")
                    result.tool_calls += 1
                    args_ = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
                    await req.listener.tool_start(item.get("id", ""), self.lookup(name, req.extra_tools), name, args_)
                elif kind == "item.completed":
                    if itype == "agent_message" and item.get("text"):
                        result.text = item["text"]
                        await req.listener.text(item["text"])
                    elif itype == "reasoning" and item.get("text"):
                        await req.listener.thought(item["text"])
                    elif itype == "mcp_tool_call":
                        out = item.get("result") or item.get("error") or ""
                        text = out if isinstance(out, str) else json.dumps(out, default=str)
                        if "Queued as draft drf_" in text:
                            result.queued_drafts.append(text.split("Queued as draft ")[1].split(";")[0].strip())
                        await req.listener.tool_end(item.get("id", ""), item.get("tool", ""), text[:6000],
                                                    item.get("status") == "failed" or bool(item.get("error")))
                elif kind == "turn.completed":
                    usage = ev.get("usage") or {}
                    result.input_tokens += int(usage.get("input_tokens") or 0)
                    result.output_tokens += int(usage.get("output_tokens") or 0)
                elif kind in ("error", "turn.failed"):
                    errors.append(json.dumps(ev.get("error") or ev.get("message") or ev)[:500])

            code, stderr = await self.spawn(argv, prompt, work, req, on_event)
            if code == -1:
                result.stop_reason = "cancelled"
                return
            if last.exists() and last.read_text().strip():
                result.text = last.read_text().strip()
        if code != 0 or (errors and not result.text):
            self.fail(code, stderr, " ".join(errors))
        result.stop_reason = "end_turn"
        self.remember(result, req)
