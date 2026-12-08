"""Read-only code tools: `code_search` and `read_file` over the product checkouts athena.yaml names (features.code_search).

To investigate a ticket Athena sometimes has to read the product's source: where an error message comes from, what a
setting does, which version changed a behaviour. These two tools read local checkouts that whoever runs the install
keeps on the Athena server, and nothing else:

- The checkouts come from `code.checkouts` in athena.yaml only (config.YAML_ONLY): the console can't add one or point
  one at another folder.
- Every path is resolved (links too) and must stay inside its checkout. A link that leads out is refused, as are
  absolute paths and `..`. Files matching `code.deny` (secrets, keys, `.git`, `node_modules`, `vendor`) or outside a
  checkout's `allow` are never read or searched. Files bigger than `code.max_file_bytes`, binary files and hidden
  files are left out.
- A person's run sees only the checkouts of the products their scope allows (scope_for); Athena's own background work
  sees every checkout. A product outside the person's scope reads as unknown.
- Both tools are L0 (they only read), and their results pass through the same redaction as every tool result
  (Toolbox.run), capped by `code.max_matches` and `code.max_output_chars`.

`code_search` uses ripgrep (`rg`) when the server has it, else a plain Python search with the same rules. Nothing here
writes, runs code or reaches the network.
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from .db import Case
from .policy import Level
from .products import product_named
from .tooling import Tool, ToolContext, schema

if TYPE_CHECKING:
    from .config import CodeCheckout, CodeConfig
    from .runtime import Athena

log = logging.getLogger("athena.code")

MAX_QUERY = 200  # characters in a search
MAX_LINE = 300  # characters of one matching line shown
SNIFF = 8192  # bytes read to tell a binary file


class CodeAccessError(ValueError):
    """A refusal the model can act on; the message never shows anything outside the checkout."""


@dataclass(frozen=True)
class Checkout:
    """One configured checkout, resolved: its product, its name and its real root folder."""

    name: str
    product_id: str
    product_name: str
    root: Path
    allow: tuple[str, ...]
    deny: tuple[str, ...]


def _matches(rel: str, patterns: tuple[str, ...] | list[str]) -> bool:
    """Whether a path inside a checkout (posix, relative) matches one of `patterns`: a pattern with no slash matches
    a file's name or any folder on its path; one with a slash matches the whole path, or a folder and everything in it.
    Compared without case, so `.ENV` on a case-insensitive disk is still `.env`."""
    rel = rel.lower()
    parts = PurePosixPath(rel).parts
    for pat in patterns:
        p = pat.lower().strip().rstrip("/")
        if not p:
            continue
        if "/" in p:
            if fnmatch.fnmatchcase(rel, p) or rel.startswith(p + "/"):
                return True
        elif any(fnmatch.fnmatchcase(part, p) for part in parts):
            return True
    return False


class CodeTools:
    def __init__(self, athena: Athena):
        self.athena = athena

    @property
    def cfg(self) -> CodeConfig:
        return self.athena.config.code

    # ----- which checkouts a run may read -----------------------------------------------------------------------

    def checkouts(self) -> list[Checkout]:
        """Every configured checkout whose product exists and whose folder is there. One that isn't is left out."""
        products = self.athena.products.all()
        out = []
        for c in self.cfg.checkouts:
            found = self._resolve(c, products)
            if found is not None:
                out.append(found)
        return out

    def _resolve(self, c: CodeCheckout, products: list[Any]) -> Checkout | None:
        product = product_named(products, c.product)
        if product is None:
            log.warning("code checkout %s: no product named %r", c.path, c.product)
            return None
        if not os.path.isabs(c.path):
            log.warning("code checkout %s: the path must be absolute", c.path)
            return None
        try:
            root = Path(c.path).resolve(strict=True)
        except OSError:
            log.warning("code checkout %s: the folder isn't there", c.path)
            return None
        if not root.is_dir():
            log.warning("code checkout %s: not a folder", c.path)
            return None
        return Checkout(name=c.name or root.name, product_id=product.id, product_name=product.name or product.slug, root=root,
                        allow=tuple(c.allow), deny=tuple(self.cfg.deny) + tuple(c.deny))

    def visible(self, ctx: ToolContext, product: str | None = None, checkout: str | None = None) -> list[Checkout]:
        """The checkouts this run reads: those of products its scope allows; of the product it names, else of the case's
        (or the chat's) product when that product has any, else all of them. Raises CodeAccessError with the choices."""
        from .tools import tool_scope

        scope = tool_scope(self.athena, ctx)
        mine = [c for c in self.checkouts() if scope.allows(c.product_id)]
        if not mine:
            raise CodeAccessError("there's no product checkout you can read. An operator adds them under `code.checkouts` "
                                  "in athena.yaml.")
        names = sorted({c.product_name for c in mine})
        if product:
            wanted = product_named(self.athena.products.all(), product)
            chosen = [c for c in mine if wanted is not None and c.product_id == wanted.id]
            if not chosen:
                raise CodeAccessError(f"there's no checkout of “{product[:80]}” you can read. Products with checkouts: "
                                      f"{', '.join(names)}.")
        else:
            own = self._run_product(ctx, scope)
            chosen = [c for c in mine if c.product_id == own] if own else []
            chosen = chosen or mine
        if checkout:
            named = [c for c in chosen if c.name == checkout]
            if not named:
                raise CodeAccessError(f"there's no checkout named “{checkout[:80]}”. Checkouts: "
                                      f"{', '.join(sorted(c.name for c in chosen))}.")
            chosen = named
        return chosen

    def _run_product(self, ctx: ToolContext, scope: Any) -> str | None:
        if ctx.case_id:
            with self.athena.db.session() as s:
                case = s.get(Case, ctx.case_id)
                if case is not None and scope.allows_case(case) and case.product_id:
                    return case.product_id
        return ctx.product_id

    # ----- paths -------------------------------------------------------------------------------------------------

    def _readable(self, co: Checkout, rel: str) -> bool:
        if not rel or rel == ".":
            return True
        if any(part.startswith(".") for part in PurePosixPath(rel).parts):  # hidden files and folders, .git among them
            return False
        if _matches(rel, co.deny):
            return False
        return not co.allow or _matches(rel, co.allow)

    def locate(self, co: Checkout, path: str, *, folder: bool = False) -> tuple[Path, str]:
        """A path the model gave, as (real path, its path inside the checkout). Refuses anything outside the checkout,
        through a link or not, and anything denied."""
        raw = (path or "").strip().replace("\\", "/")
        if "\x00" in raw:
            raise CodeAccessError("that path isn't valid")
        if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw) or ".." in PurePosixPath(raw).parts:
            raise CodeAccessError("give a path inside the checkout, such as src/app.py (no leading / and no ..)")
        asked = PurePosixPath(raw or ".").as_posix()
        if asked != "." and not self._readable(co, asked):
            raise CodeAccessError(f"{asked} can't be read: it is hidden, a secret or outside what this checkout allows")
        try:
            real = (co.root / asked).resolve(strict=True)
        except (OSError, RuntimeError):
            raise CodeAccessError(f"{asked} isn't in {co.name}") from None
        if real != co.root and not real.is_relative_to(co.root):
            raise CodeAccessError(f"{asked} leads outside {co.name}, so it can't be read")
        rel = real.relative_to(co.root).as_posix() if real != co.root else "."
        if rel != "." and not self._readable(co, rel):  # where a link inside the checkout really leads
            raise CodeAccessError(f"{asked} can't be read: it is hidden, a secret or outside what this checkout allows")
        if folder and not real.is_dir():
            raise CodeAccessError(f"{asked} isn't a folder")
        if not folder and not real.is_file():
            raise CodeAccessError(f"{asked} isn't a file")
        return real, rel

    def _file_ok(self, co: Checkout, real: Path) -> bool:
        """A file the search may open: inside the checkout once resolved, allowed, not too big, not binary."""
        try:
            target = real.resolve(strict=True)
            if target != co.root and not target.is_relative_to(co.root):
                return False
            if not self._readable(co, target.relative_to(co.root).as_posix()) or not target.is_file():
                return False
            if target.stat().st_size > self.cfg.max_file_bytes:
                return False
            with open(target, "rb") as f:
                return b"\x00" not in f.read(SNIFF)
        except OSError:
            return False

    # ----- the tools ---------------------------------------------------------------------------------------------

    def tools(self) -> list[Tool]:
        S = {"type": "string"}
        where = {"product": {**S, "description": "Product name or slug. Default: the case's product (or the chat's), "
                                                 "else every product whose code you can read."},
                 "checkout": {**S, "description": "One checkout's name, when a product has several."}}
        return [
            Tool("code_search",
                 "Search the source code of the product (local read-only checkouts the operator set up) for a string or "
                 "regular expression: an error message, a function, a setting name. Returns file:line: text matches. "
                 "Use it to find where something comes from, then read_file to read around it.",
                 schema({"query": {**S, "description": "Text to find. Case-insensitive unless it has capitals."},
                         "regex": {"type": "boolean", "description": "Treat query as a regular expression (default: plain text)."},
                         "path": {**S, "description": "Search only this folder inside the checkout, e.g. src/billing."},
                         "glob": {**S, "description": "Only files matching this pattern, e.g. *.php."},
                         **where}, ["query"]),
                 self.code_search, level=Level.READ, kind="search", source="code"),
            Tool("read_file",
                 "Read a file from the product's source code (a local read-only checkout), with line numbers. Give the "
                 "path code_search returned. Secrets, keys and vendored folders can't be read.",
                 schema({"path": {**S, "description": "Path inside the checkout, e.g. src/app/Billing.php."},
                         "start_line": {"type": "integer", "description": "First line to read (default 1)."},
                         "end_line": {"type": "integer", "description": "Last line to read."},
                         **where}, ["path"]),
                 self.read_file, level=Level.READ, kind="read", source="code"),
        ]

    async def read_file(self, i: dict[str, Any], ctx: ToolContext) -> str:
        chosen = self.visible(ctx, i.get("product"), i.get("checkout"))
        errors: list[str] = []
        for co in chosen:  # the first checkout that has the file; several only when the model named none
            try:
                real, rel = self.locate(co, str(i["path"]))
            except CodeAccessError as e:
                errors.append(str(e))
                continue
            return await asyncio.to_thread(self._read, co, real, rel, i)
        raise CodeAccessError(errors[0] if len(chosen) == 1 else f"{i['path']} isn't readable in "
                              f"{', '.join(c.name for c in chosen)}")

    def _read(self, co: Checkout, real: Path, rel: str, i: dict[str, Any]) -> str:
        size = real.stat().st_size
        if size > self.cfg.max_file_bytes:
            raise CodeAccessError(f"{rel} is {size // 1024} KB, over the {self.cfg.max_file_bytes // 1024} KB limit. "
                                  "Use code_search to find the lines you need.")
        data = real.read_bytes()
        if b"\x00" in data[:SNIFF]:
            raise CodeAccessError(f"{rel} is a binary file")
        lines = data.decode("utf-8", errors="replace").splitlines()
        start = max(1, int(i.get("start_line") or 1))
        end = int(i.get("end_line") or (start + self.cfg.max_read_lines - 1))
        end = min(len(lines), end, start + self.cfg.max_read_lines - 1)
        head = f"{co.name}:{rel} (lines {start}-{end} of {len(lines)})\n"
        body, budget = [], self.cfg.max_output_chars - len(head)
        for n in range(start, end + 1):
            line = f"{n:>5}  {lines[n - 1]}"
            if budget - len(line) - 1 < 0:
                body.append(f"[stopped at line {n - 1}: output limit; read on with start_line={n}]")
                break
            body.append(line)
            budget -= len(line) + 1
        else:
            if end < len(lines):
                body.append(f"[more: start_line={end + 1}]")
        return head + "\n".join(body)

    async def code_search(self, i: dict[str, Any], ctx: ToolContext) -> str:
        query = str(i["query"])
        if not query.strip():
            raise CodeAccessError("give something to search for")
        if len(query) > MAX_QUERY:
            raise CodeAccessError(f"keep the search under {MAX_QUERY} characters")
        regex = bool(i.get("regex"))
        if regex:
            try:
                re.compile(query)
            except re.error as e:
                raise CodeAccessError(f"that regular expression isn't valid: {e}") from None
        glob = str(i.get("glob") or "").strip() or None
        if glob and ("/" in glob and ".." in glob):
            raise CodeAccessError("the glob may not leave the checkout")
        chosen = self.visible(ctx, i.get("product"), i.get("checkout"))
        hits: list[str] = []
        more = False
        deadline = time.monotonic() + self.cfg.timeout_seconds
        for co in chosen:
            base, _ = self.locate(co, str(i.get("path") or "."), folder=True)
            left = self.cfg.max_matches - len(hits)
            if left <= 0:
                more = True
                break
            found, cut = await self._search(co, base, query, regex, glob, left, deadline)
            hits += found
            more = more or cut
        if not hits:
            where = ", ".join(c.name for c in chosen)
            return f"No matches for {query!r} in {where}."
        text = "\n".join(hits)
        if len(text) > self.cfg.max_output_chars:
            text = text[: self.cfg.max_output_chars].rsplit("\n", 1)[0]
            more = True
        if more:
            text += "\n[more matches not shown: narrow the search with path, glob or a longer query]"
        return text

    async def _search(self, co: Checkout, base: Path, query: str, regex: bool, glob: str | None, limit: int,
                      deadline: float) -> tuple[list[str], bool]:
        rg = shutil.which("rg")
        if rg:
            try:
                return await self._ripgrep(rg, co, base, query, regex, glob, limit, deadline)
            except OSError as e:  # rg there but won't run: the plain search still works
                log.warning("code_search: rg failed (%s); searching without it", e)
        return await asyncio.to_thread(self._python_search, co, base, query, regex, glob, limit, deadline)

    def _format(self, co: Checkout, rel: str, line_no: int, text: str) -> str:
        text = text.rstrip("\r\n")
        if len(text) > MAX_LINE:
            text = text[:MAX_LINE] + " …"
        return f"{co.name}:{rel}:{line_no}: {text.strip()}"

    async def _ripgrep(self, rg: str, co: Checkout, base: Path, query: str, regex: bool, glob: str | None, limit: int,
                       deadline: float) -> tuple[list[str], bool]:
        args = [rg, "--no-config", "--line-number", "--with-filename", "--no-heading", "--color", "never", "--smart-case", "--null",
                "--no-follow", "--max-filesize", str(self.cfg.max_file_bytes), "--max-columns", str(MAX_LINE * 2),
                "--max-count", str(limit)]
        if not regex:
            args.append("--fixed-strings")
        for pat in co.deny:
            args += ["--glob", f"!{pat}"]
        if glob:
            args += ["--glob", glob]
        args += ["-e", query, "--", "."]
        proc = await asyncio.create_subprocess_exec(*args, cwd=str(base), stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                                                    env={"PATH": os.environ.get("PATH", ""), "LC_ALL": "C.UTF-8"})
        assert proc.stdout is not None
        hits: list[str] = []
        cut = False
        try:
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    cut = True
                    break
                try:
                    raw = await asyncio.wait_for(proc.stdout.readline(), left)
                except TimeoutError:
                    cut = True
                    break
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace")
                path, _, rest = line.rstrip("\n").partition("\x00")  # --null: the file name ends at a NUL
                m = re.match(r"^(\d+):(.*)$", rest, re.S)
                if not path or not m:
                    continue
                path = path[2:] if path.startswith("./") else path
                real = base / path
                if not self._file_ok(co, real):  # rg's own rules and ours: a file ours refuse never shows
                    continue
                rel = real.resolve().relative_to(co.root).as_posix()
                if len(hits) >= limit:
                    cut = True
                    break
                hits.append(self._format(co, rel, int(m.group(1)), m.group(2)))
        finally:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), 5)
        return hits, cut

    def _python_search(self, co: Checkout, base: Path, query: str, regex: bool, glob: str | None, limit: int,
                       deadline: float) -> tuple[list[str], bool]:
        flags = 0 if any(ch.isupper() for ch in query) else re.IGNORECASE
        pattern = re.compile(query if regex else re.escape(query), flags)
        hits: list[str] = []
        for folder, dirs, files in os.walk(base, followlinks=False):
            here = Path(folder)
            rel_dir = here.relative_to(co.root).as_posix() if here != co.root else ""
            dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not _matches(f"{rel_dir}/{d}".lstrip("/"), co.deny))
            for name in sorted(files):
                if time.monotonic() > deadline:
                    return hits, True
                rel = f"{rel_dir}/{name}".lstrip("/")
                if glob and not (fnmatch.fnmatch(name, glob) or fnmatch.fnmatch(rel, glob)):
                    continue
                real = here / name
                if not self._file_ok(co, real):
                    continue
                shown = real.resolve().relative_to(co.root).as_posix()
                try:
                    with open(real, encoding="utf-8", errors="replace") as f:
                        for n, line in enumerate(f, start=1):
                            if len(line) > 4 * MAX_LINE and regex:  # a long line can make a regex crawl
                                continue
                            if pattern.search(line):
                                if len(hits) >= limit:
                                    return hits, True
                                hits.append(self._format(co, shown, n, line))
                except OSError:
                    continue
        return hits, False
