"""Subscription-friendly providers: drive the official Claude Code or Codex CLI in headless mode.

Two ways to run them:
- a person's own AI (`personal`, the usual way): each person connects their own Claude or ChatGPT plan
  (ai_connections.py) and a run for them gets their sign-in only, through RunRequest.env, with the server's own
  sign-in variables removed. It runs only that person's chats, never background work.
- the team's model (`model.provider: claude-code | codex`): the CLI the server itself is signed in to.

Either way the CLI gets Athena's tools over MCP (`athena mcp-serve`) and nothing else. Every tool call still passes
through Athena's autonomy gate inside that MCP server, so L3+ actions become drafts for human approval.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, ClassVar

from .base import BrainUnavailable, Provider, ProviderError, RunRequest, RunResult

log = logging.getLogger("athena.providers.cli")

MCP_SERVER_NAME = "athena"
AUTH_HINTS = ("not logged in", "please log in", "/login", "invalid api key", "authentication", "unauthorized", "codex login")
# The server's variables `athena mcp-serve` needs for the chat's tools: the key that decrypts stored secrets (connectors
# and MCP servers added in the console, people's own FreeScout sign-ins), the team's freescout-mcp, and the N8N_
# secrets of n8n workflow tools. Nothing else of the server's environment reaches the helper.
HELPER_ENV = ("ATHENA_SECRET_KEY", "FREESCOUT_MCP_URL", "FREESCOUT_MCP_TOKEN")
HELPER_ENV_PREFIX = "N8N_"


def helper_env() -> dict[str, str]:
    """HELPER_ENV and N8N_* from the server's environment, where set."""
    return {k: v for k, v in os.environ.items() if v and (k in HELPER_ENV or k.startswith(HELPER_ENV_PREFIX))}


def _env_value(value: str) -> str:
    """A .env value that config.parse_env_value reads back exactly."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def _write_private(path: Path, text: str) -> None:
    """Created with mode 600 from the start, so it is never readable by anyone else, not even for a moment."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


class CliProvider(Provider):
    binary: ClassVar[str] = ""
    supports_permission = False
    personal: bool = False  # a person's own AI: runs only with their RunRequest.env, and a failure is theirs alone
    locate: Any = None  # for a person's own AI: finds the CLI each time (ai_connections.binary)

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

    def mcp_launch(self, req: RunRequest, secrets_dir: Path) -> tuple[str, list[str], dict[str, str]]:
        """How the CLI should start Athena's MCP server for this run.

        The server gets the already-interpolated config, without the secrets it never uses (Config.for_mcp_serve),
        and a `.env` beside it with the few server variables its tools need (helper_env), both in a private 0700
        directory that is not the CLI's working directory. So it works although neither CLI passes the server's
        environment through (a person's run doesn't even have it), and no secret ever appears in a command line.
        The directory goes when the run ends: a CLI may start the helper more than once in a run.
        """
        cfg_path = secrets_dir / "athena-config.json"
        _write_private(cfg_path, json.dumps(self.config.for_mcp_serve()))
        if extra := helper_env():
            _write_private(secrets_dir / ".env", "".join(f"{k}={_env_value(v)}\n" for k, v in extra.items()))
        env = {
            "ATHENA_CONFIG": str(cfg_path),
            "ATHENA_ORIGIN": req.ctx.origin,
            "ATHENA_ACTOR": f"athena ({self.name})",
        }
        if req.ctx.case_id:
            env["ATHENA_CASE_ID"] = req.ctx.case_id
        if req.ctx.incident_id:
            env["ATHENA_INCIDENT_ID"] = req.ctx.incident_id
        if req.ctx.run_id:
            env["ATHENA_RUN_ID"] = req.ctx.run_id
        if req.ctx.operator:  # whose chat this is, so the MCP tools apply their scope (PRD R18)
            env["ATHENA_OPERATOR"] = req.ctx.operator
        if req.ctx.product_id:  # the product the chat is about: its knowledge only
            env["ATHENA_PRODUCT_ID"] = req.ctx.product_id
        return sys.executable, ["-m", "athena", "mcp-serve"], env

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
        """A person's own AI runs only with that person's sign-in (never the server's, never for background work)."""
        if self.personal and req.env is None:
            raise BrainUnavailable("a person's own AI runs only that person's chats")

    @staticmethod
    def run_environment(req: RunRequest) -> dict[str, str]:
        """A person's run: a few plain variables of the server's, their own folder as HOME and their own sign-in, and
        nothing else (ai_connections.apply_env). The team's model: the server's environment, whose sign-in it uses."""
        if req.env is None:
            return {**os.environ, "NO_COLOR": "1"}
        from ..ai_connections import apply_env

        return apply_env(req.env)

    async def spawn(self, args: list[str], stdin_text: str, cwd: Path, req: RunRequest, on_line: Any) -> tuple[int, str]:
        env = self.run_environment(req)
        proc = await asyncio.create_subprocess_exec(*args, cwd=str(cwd), env=env, stdin=asyncio.subprocess.PIPE,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                    limit=64 * 1024 * 1024)
        assert proc.stdin and proc.stdout and proc.stderr
        proc.stdin.write(stdin_text.encode())
        await proc.stdin.drain()
        proc.stdin.close()
        stderr_chunks: list[bytes] = []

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
        try:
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
            for w in waiters[1:]:
                w.cancel()
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
        if (stopped := pump.exception()) is not None:  # an event handler stopped the run (a refused command)
            raise stopped
        return proc.returncode or 0, b"".join(stderr_chunks).decode(errors="replace")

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
        with tempfile.TemporaryDirectory(prefix="athena-claude-") as tmp, tempfile.TemporaryDirectory(prefix="athena-cfg-") as secret:
            work = Path(tmp)
            command, args, env = self.mcp_launch(req, Path(secret))
            mcp_config = {"mcpServers": {MCP_SERVER_NAME: {"type": "stdio", "command": command, "args": args, "env": env}}}
            argv = [
                self.executable() or self.binary, "-p",
                "--output-format", "stream-json", "--verbose",
                "--tools", "",                                  # no Bash/Read/Edit/Web: Athena's tools only
                "--strict-mcp-config", "--mcp-config", json.dumps(mcp_config),
                "--allowedTools", f"mcp__{MCP_SERVER_NAME}",
                "--permission-mode", "dontAsk",
                "--system-prompt", self.system_prompt,
                "--setting-sources", "local",                   # ignore user/project settings and hooks
                "--no-session-persistence",
            ]
            if self.config.model.name:
                argv += ["--model", self.config.model.name]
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
                            name = self.short(block.get("name", ""))
                            names[block.get("id", "")] = name
                            result.tool_calls += 1
                            await req.listener.tool_start(block.get("id", ""), self.lookup(name, None), name, block.get("input") or {})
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
        with tempfile.TemporaryDirectory(prefix="athena-codex-") as tmp, tempfile.TemporaryDirectory(prefix="athena-cfg-") as secret:
            work = Path(tmp)  # Codex's sandbox root: stays empty
            command, args, env = self.mcp_launch(req, Path(secret))
            last = Path(secret) / "last-message.txt"
            argv = [
                self.executable() or self.binary, "exec", "--json",
                "--skip-git-repo-check", "--ephemeral", "--ignore-user-config",
                "--sandbox", "read-only", "-C", str(work), "-o", str(last),
                *NO_COMMANDS,
                "-c", 'approval_policy="never"',
                "-c", 'shell_environment_policy.inherit="none"',
                "-c", f"mcp_servers.{MCP_SERVER_NAME}.command={_toml(command)}",
                "-c", f"mcp_servers.{MCP_SERVER_NAME}.args={_toml(args)}",
                "-c", f"mcp_servers.{MCP_SERVER_NAME}.env={_toml(env)}",
                # Codex asks before every MCP call; Athena's own gate decides instead (L3+ become drafts).
                "-c", f'mcp_servers.{MCP_SERVER_NAME}.default_tools_approval_mode="approve"',
            ]
            if self.config.model.name:
                argv += ["-m", self.config.model.name]
            argv.append("-")  # prompt on stdin
            prompt = (f"<athena_operating_instructions>\n{self.system_prompt}\n</athena_operating_instructions>\n\n"
                      "Use only the `athena` MCP tools to act.\n\n" + self.prompt(req))
            errors: list[str] = []

            async def on_event(ev: dict[str, Any]) -> None:
                kind = ev.get("type", "")
                item = ev.get("item") or {}
                itype = item.get("type") or item.get("item_type") or ""
                if itype == "command_execution":  # turned off (NO_COMMANDS): if one shows up anyway, the run ends here
                    log.warning("codex tried to run a command (run %s): %s", req.ctx.run_id, str(item.get("command", ""))[:200])
                    raise self.command_refused()
                if kind == "item.started" and itype == "mcp_tool_call":
                    name = item.get("tool", "")
                    result.tool_calls += 1
                    args_ = item.get("arguments") if isinstance(item.get("arguments"), dict) else {}
                    await req.listener.tool_start(item.get("id", ""), self.lookup(name, None), name, args_)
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
