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

`code_search` uses ripgrep (`rg`) when the server has it, else a plain Python search with the same rules. Without `rg`
a search is plain text only: Python's regular expressions can backtrack for minutes on one line, and nothing can stop
a thread once it is in one. A case run reads only its case's product. A case whose code was read waits for a person
before anything is sent on it (autosend.py). Nothing here writes, runs code or reaches the network.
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
READ_MARK = "code_read"  # kv namespace: case id -> when a run on it last read the product's code (autosend holds those)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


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


def _could_hold(rel: str, patterns: tuple[str, ...] | list[str]) -> bool:
    """Whether a folder may hold something `patterns` allow, so a search may go into it: `src` for `src/**` or
    `src/*.php`, `config` for `config/*.php`. A pattern with no slash names files anywhere, so any folder may."""
    parts = PurePosixPath(rel.lower()).parts
    for pat in patterns:
        p = pat.lower().strip().rstrip("/")
        if not p:
            continue
        if "/" not in p:
            return True
        segs = p.split("/")
        for i, part in enumerate(parts):
            if i >= len(segs):
                return True  # the pattern names a folder above this one: everything in it is allowed
            if segs[i] == "**":
                return True
            if not fnmatch.fnmatchcase(part, segs[i]):
                break
        else:
            return True  # every part of the folder fits the pattern's start
    return False


def _open_nofollow(path: Path) -> Any:
    """Open a file for reading, refusing a link put in its place since it was checked."""
    return os.fdopen(os.open(path, os.O_RDONLY | _NOFOLLOW), "rb")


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
        pinned = self._case_product(ctx, scope)
        if pinned is not None:  # a case run reads its case's product only, like its knowledge (tools.knowledge_product)
            wanted = product_named(self.athena.products.all(), product) if product else None
            if product and (wanted is None or wanted.id != pinned):
                raise CodeAccessError("this run is about one case, so it reads only that case's product's code")
            chosen = [c for c in mine if c.product_id == pinned]
            if not chosen:
                raise CodeAccessError("there's no checkout of this case's product")
        elif product:
            wanted = product_named(self.athena.products.all(), product)
            chosen = [c for c in mine if wanted is not None and c.product_id == wanted.id]
            if not chosen:
                raise CodeAccessError(f"there's no checkout of “{product[:80]}” you can read. Products with checkouts: "
                                      f"{', '.join(names)}.")
        else:
            chosen = [c for c in mine if c.product_id == ctx.product_id] if ctx.product_id else []
            chosen = chosen or mine
        if checkout:
            named = [c for c in chosen if c.name == checkout]
            if not named:
                raise CodeAccessError(f"there's no checkout named “{checkout[:80]}”. Checkouts: "
                                      f"{', '.join(sorted(c.name for c in chosen))}.")
            chosen = named
        return chosen

    def _case_product(self, ctx: ToolContext, scope: Any) -> str | None:
        """The product of the run's case, when it has one. A case out of scope reads as unknown."""
        if not ctx.case_id:
            return None
        with self.athena.db.session() as s:
            case = s.get(Case, ctx.case_id)
            if case is None or not scope.allows_case(case):
                raise CodeAccessError(f"unknown case {ctx.case_id}")
            return case.product_id or None

    def readable_by(self, ctx: ToolContext) -> bool:
        """Whether this run has any checkout to read (the draft task only names the code tools then)."""
        try:
            return bool(self.visible(ctx))
        except CodeAccessError:
            return False

    def _mark(self, ctx: ToolContext) -> None:
        if ctx.case_id:
            self.athena.db.kv_set(READ_MARK, ctx.case_id, time.time())

    # ----- paths -------------------------------------------------------------------------------------------------

    def _readable(self, co: Checkout, rel: str, *, folder: bool = False) -> bool:
        if not rel or rel == ".":
            return True
        if any(part.startswith(".") for part in PurePosixPath(rel).parts):  # hidden files and folders, .git among them
            return False
        if _matches(rel, co.deny):
            return False
        return not co.allow or _matches(rel, co.allow) or (folder and _could_hold(rel, co.allow))

    def locate(self, co: Checkout, path: str, *, folder: bool = False) -> tuple[Path, str]:
        """A path the model gave, as (real path, its path inside the checkout). Refuses anything outside the checkout,
        through a link or not, and anything denied."""
        raw = (path or "").strip().replace("\\", "/")
        if "\x00" in raw:
            raise CodeAccessError("that path isn't valid")
        if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw) or ".." in PurePosixPath(raw).parts:
            raise CodeAccessError("give a path inside the checkout, such as src/app.py (no leading / and no ..)")
        asked = PurePosixPath(raw or ".").as_posix()
        if asked != "." and not self._readable(co, asked, folder=folder):
            raise CodeAccessError(f"{asked} can't be read: it is hidden, a secret or outside what this checkout allows")
        try:
            real = (co.root / asked).resolve(strict=True)
        except (OSError, RuntimeError):
            raise CodeAccessError(f"{asked} isn't in {co.name}") from None
        if real != co.root and not real.is_relative_to(co.root):
            raise CodeAccessError(f"{asked} leads outside {co.name}, so it can't be read")
        rel = real.relative_to(co.root).as_posix() if real != co.root else "."
        if rel != "." and not self._readable(co, rel, folder=folder):  # where a link inside the checkout really leads
            raise CodeAccessError(f"{asked} can't be read: it is hidden, a secret or outside what this checkout allows")
        if folder and not real.is_dir():
            raise CodeAccessError(f"{asked} isn't a folder")
        if not folder and not real.is_file():
            raise CodeAccessError(f"{asked} isn't a file")
        return real, rel

    def _file_ok(self, co: Checkout, real: Path) -> Path | None:
        """The real path of a file the search may open (inside the checkout once resolved, allowed, not too big, not
        binary), else None."""
        try:
            target = real.resolve(strict=True)
            if target != co.root and not target.is_relative_to(co.root):
                return None
            if not self._readable(co, target.relative_to(co.root).as_posix()) or not target.is_file():
                return None
            if target.stat().st_size > self.cfg.max_file_bytes:
                return None
            with _open_nofollow(target) as f:
                return target if b"\x00" not in f.read(SNIFF) else None
        except OSError:
            return None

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
            out = await asyncio.to_thread(self._read, co, real, rel, i)
            self._mark(ctx)
            return out
        raise CodeAccessError(errors[0] if len(chosen) == 1 else f"{i['path']} isn't readable in "
                              f"{', '.join(c.name for c in chosen)}")

    def _read(self, co: Checkout, real: Path, rel: str, i: dict[str, Any]) -> str:
        size = real.stat().st_size
        if size > self.cfg.max_file_bytes:
            raise CodeAccessError(f"{rel} is {size // 1024} KB, over the {self.cfg.max_file_bytes // 1024} KB limit. "
                                  "Use code_search to find the lines you need.")
        try:
            with _open_nofollow(real) as f:
                data = f.read(self.cfg.max_file_bytes + 1)
        except OSError:
            raise CodeAccessError(f"{rel} can't be read") from None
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
        rg = shutil.which("rg")
        if regex and not rg:
            raise CodeAccessError("regular expressions need ripgrep (rg) on the Athena server, and it isn't there. "
                                  "Search for plain text instead (regex: false).")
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
        searched: list[Checkout] = []
        errors: list[str] = []
        for co in chosen:
            try:  # a folder one checkout lacks doesn't stop the search in the others
                base, _ = self.locate(co, str(i.get("path") or "."), folder=True)
            except CodeAccessError as e:
                errors.append(str(e))
                continue
            searched.append(co)
            left = self.cfg.max_matches - len(hits)
            if left <= 0:
                more = True
                break
            found, cut = await self._search(rg, co, base, query, regex, glob, left, deadline)
            hits += found
            more = more or cut
        if not searched:
            raise CodeAccessError(errors[0] if len(errors) == 1 else "; ".join(errors[:3]))
        self._mark(ctx)
        chosen = searched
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

    async def _search(self, rg: str | None, co: Checkout, base: Path, query: str, regex: bool, glob: str | None, limit: int,
                      deadline: float) -> tuple[list[str], bool]:
        if rg:
            try:
                return await self._ripgrep(rg, co, base, query, regex, glob, limit, deadline)
            except OSError as e:  # rg there but won't run
                if regex:
                    raise CodeAccessError("the search couldn't run; try plain text (regex: false)") from None
                log.warning("code_search: rg failed (%s); searching without it", e)
        # Plain text only, with the deadline checked on every line; wait_for gives the run its answer on time even if
        # one read is slow (the thread then stops at its next line).
        try:
            return await asyncio.wait_for(asyncio.to_thread(self._python_search, co, base, query, glob, limit, deadline),
                                          max(0.1, deadline - time.monotonic()) + 1)
        except TimeoutError:
            return [], True

    def _format(self, co: Checkout, rel: str, line_no: int, text: str) -> str:
        text = text.rstrip("\r\n")
        if len(text) > MAX_LINE:
            text = text[:MAX_LINE] + " …"
        return f"{co.name}:{rel}:{line_no}: {text.strip()}"

    async def _ripgrep(self, rg: str, co: Checkout, base: Path, query: str, regex: bool, glob: str | None, limit: int,
                       deadline: float) -> tuple[list[str], bool]:
        args = [rg, "--no-config", "--no-messages", "--line-number", "--with-filename", "--no-heading", "--color", "never", "--smart-case", "--null",
                "--no-follow", "--max-filesize", str(self.cfg.max_file_bytes), "--max-columns", str(MAX_LINE * 2),
                "--max-count", str(limit)]
        if not regex:
            args.append("--fixed-strings")
        if glob:  # before the deny globs: in rg the last matching glob wins, so a deny always does
            args += ["--glob", glob]
        for pat in co.deny:
            args += ["--glob", f"!{pat}"]
        args += ["-e", query, "--", "."]
        proc = await asyncio.create_subprocess_exec(*args, cwd=str(base), stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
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
                target = self._file_ok(co, base / path)
                if target is None:  # rg's own rules and ours: a file ours refuse never shows
                    continue
                rel = target.relative_to(co.root).as_posix()
                if len(hits) >= limit:
                    cut = True
                    break
                hits.append(self._format(co, rel, int(m.group(1)), m.group(2)))
        finally:
            if proc.returncode is None and cut:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), 5)
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
        if proc.returncode == 2 and not hits and not cut:  # 2: rg failed (a pattern it can't use), not "no matches"
            err = b""
            if proc.stderr is not None:
                with contextlib.suppress(Exception):
                    err = await asyncio.wait_for(proc.stderr.read(2000), 1)
            words = " ".join(err.decode("utf-8", errors="replace").split())[:300]
            raise CodeAccessError(f"the search couldn't run: {words or 'ripgrep refused it'}")
        return hits, cut

    def _python_search(self, co: Checkout, base: Path, query: str, glob: str | None, limit: int,
                       deadline: float) -> tuple[list[str], bool]:
        """Plain text, smart case like rg: no regular expressions here (see the module docstring)."""
        fold = not any(ch.isupper() for ch in query)
        needle = query.lower() if fold else query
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
                target = self._file_ok(co, here / name)
                if target is None:
                    continue
                shown = target.relative_to(co.root).as_posix()
                try:
                    with _open_nofollow(target) as raw:
                        for n, bline in enumerate(raw, start=1):
                            if time.monotonic() > deadline:
                                return hits, True
                            line = bline.decode("utf-8", errors="replace")
                            if needle in (line.lower() if fold else line):
                                if len(hits) >= limit:
                                    return hits, True
                                hits.append(self._format(co, shown, n, line))
                except OSError:
                    continue
        return hits, False
